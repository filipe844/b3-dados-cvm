"""
Baixa os dados abertos da CVM e calcula, para cada código de negociação da B3,
os fundamentos usados pelo painel: lucro dos últimos 12 meses (controladora),
patrimônio líquido da controladora, número de ações, LPA, VPA, ROE e
dividendos por ação dos últimos 12 meses.

Fontes (todas oficiais, https://dados.cvm.gov.br):
  - Cadastro:        CIA_ABERTA/CAD/DADOS/cad_cia_aberta.csv
  - Códigos (FCA):   CIA_ABERTA/DOC/FCA/DADOS/fca_cia_aberta_<ano>.zip
  - Balanço anual:   CIA_ABERTA/DOC/DFP/DADOS/dfp_cia_aberta_<ano>.zip
  - Trimestral:      CIA_ABERTA/DOC/ITR/DADOS/itr_cia_aberta_<ano>.zip

Saídas em data/:
  - fundamentos.csv   uma linha por código de negociação
  - conferir.csv      empresas com algum sinal de dado estranho (não somem do mapa)
  - resumo.json       contagens e data da execução
"""
import io
import json
import sys
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import requests

BASE = "https://dados.cvm.gov.br/dados/CIA_ABERTA"
OUT = Path(__file__).resolve().parent.parent / "data"
OUT.mkdir(exist_ok=True)
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "b3-dados-cvm (dados abertos CVM)"


# ---------------------------------------------------------------- download
def baixar(url: str) -> bytes | None:
    r = SESSION.get(url, timeout=300)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.content


def ler_csv(raw: bytes) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(raw), sep=";", encoding="latin-1", dtype=str, low_memory=False)


def abrir_zip(url: str) -> zipfile.ZipFile | None:
    raw = baixar(url)
    return zipfile.ZipFile(io.BytesIO(raw)) if raw else None


def tabela(z: zipfile.ZipFile, trecho: str) -> pd.DataFrame:
    """Lê do zip o primeiro arquivo cujo nome contém o trecho (ex.: '_DRE_con_')."""
    for nome in z.namelist():
        if trecho in nome:
            return ler_csv(z.read(nome))
    return pd.DataFrame()


# ---------------------------------------------------------------- utilidades
def valor(df: pd.DataFrame) -> pd.Series:
    """VL_CONTA em reais, respeitando ESCALA_MOEDA (MIL ou UNIDADE)."""
    v = pd.to_numeric(df["VL_CONTA"], errors="coerce")
    escala = df.get("ESCALA_MOEDA", pd.Series("UNIDADE", index=df.index)).str.upper().fillna("UNIDADE")
    return v * escala.map(lambda e: 1000.0 if e.startswith("MIL") else 1.0)


def ultima_versao(df: pd.DataFrame) -> pd.DataFrame:
    """Fica só com a última versão (reapresentação) de cada documento."""
    if df.empty:
        return df
    df = df.copy()
    df["VERSAO_N"] = pd.to_numeric(df["VERSAO"], errors="coerce").fillna(0)
    mx = df.groupby(["CNPJ_CIA", "DT_REFER"])["VERSAO_N"].transform("max")
    return df[df["VERSAO_N"] == mx]


def lucro_controladora(dre: pd.DataFrame) -> pd.DataFrame:
    """Linhas de lucro atribuído à controladora (ou lucro do período, quando não há a quebra)."""
    if dre.empty:
        return dre
    d = dre.copy()
    ds = d["DS_CONTA"].str.lower().fillna("")
    contr = d[(d["CD_CONTA"].str.match(r"^3\.\d{2}\.01$")) & ds.str.contains("controladora")]
    # empresas sem acionistas não controladores: lucro do período (conta 3.11 ou equivalente)
    periodo = d[ds.str.contains("lucro") & ds.str.contains("per[ií]odo") & d["CD_CONTA"].str.match(r"^3\.\d{2}$")]
    contr = contr.assign(prio=0)
    periodo = periodo.assign(prio=1)
    junto = pd.concat([contr, periodo])
    junto["V"] = valor(junto)
    junto = junto[~((junto["prio"] == 0) & (junto["V"].fillna(0) == 0))]
    junto = junto.sort_values("prio").drop_duplicates(["CNPJ_CIA", "DT_REFER", "DT_INI_EXERC", "DT_FIM_EXERC", "ORDEM_EXERC"])
    return junto


def pl_controladora(bpp: pd.DataFrame) -> pd.DataFrame:
    """Patrimônio líquido atribuído à controladora = PL total menos não controladores."""
    if bpp.empty:
        return bpp
    d = bpp[bpp["ORDEM_EXERC"].str.upper().str.startswith("ÚLTIMO") | bpp["ORDEM_EXERC"].str.upper().str.startswith("ULTIMO")].copy()
    d["V"] = valor(d)
    ds = d["DS_CONTA"].str.lower().fillna("")
    total = d[ds.str.contains("patrim[oô]nio l[ií]quido") & d["CD_CONTA"].str.match(r"^2\.\d{2}$")]
    minor = d[ds.str.contains("n[aã]o controlador") & d["CD_CONTA"].str.match(r"^2\.\d{2}\.\d{2}$")]
    t = total.groupby(["CNPJ_CIA", "DT_REFER"])["V"].first()
    m = minor.groupby(["CNPJ_CIA", "DT_REFER"])["V"].first()
    out = pd.DataFrame({"pl_total": t}).join(pd.DataFrame({"minor": m}), how="left").fillna({"minor": 0})
    out["pl"] = out["pl_total"] - out["minor"]
    return out.reset_index()


def dividendos_pagos(dfc: pd.DataFrame) -> pd.DataFrame:
    """Dividendos e JCP pagos no período (fluxo de financiamento, sempre positivo)."""
    if dfc.empty:
        return dfc
    d = dfc.copy()
    ds = d["DS_CONTA"].str.lower().fillna("")
    sel = d[d["CD_CONTA"].str.startswith("6.03") & (ds.str.contains("dividend") | ds.str.contains("juros sobre (?:o )?capital") | ds.str.contains("provento") | ds.str.contains(r"\bjcp\b"))
            & ~ds.str.contains("receb")]
    sel = sel.assign(V=valor(sel).abs())
    return sel.groupby(["CNPJ_CIA", "DT_REFER", "DT_INI_EXERC", "DT_FIM_EXERC", "ORDEM_EXERC"], as_index=False)["V"].sum()


def acoes_em_circulacao(cap: pd.DataFrame) -> pd.DataFrame:
    if cap.empty:
        return cap
    c = cap.copy()
    tot = pd.to_numeric(c.get("QT_ACAO_TOTAL_CAP_INTEGR"), errors="coerce")
    tes = pd.to_numeric(c.get("QT_ACAO_TOTAL_TESOURO"), errors="coerce").fillna(0)
    c["acoes"] = tot - tes
    c = c.sort_values("DT_REFER").groupby("CNPJ_CIA", as_index=False).last()
    return c[["CNPJ_CIA", "DT_REFER", "acoes"]]


def anual(df: pd.DataFrame) -> pd.DataFrame:
    """Valores do exercício fechado (DFP, ordem ÚLTIMO)."""
    if df.empty or "ORDEM_EXERC" not in df.columns:
        return pd.DataFrame(columns=["CNPJ_CIA", "DT_REFER", "V"])
    u = df[df["ORDEM_EXERC"].str.upper().str.contains("LTIMO") & ~df["ORDEM_EXERC"].str.upper().str.contains("PEN")]
    return u.groupby("CNPJ_CIA", as_index=False).agg(DT_REFER=("DT_REFER", "max"), V=("V", "last"))


def acumulado_ano(df: pd.DataFrame) -> pd.DataFrame:
    """No ITR mais recente de cada empresa: acumulado do ano atual e o mesmo período do ano anterior."""
    if df.empty or "DT_INI_EXERC" not in df.columns:
        return pd.DataFrame(columns=["CNPJ_CIA", "DT_REFER", "atual", "anterior"])
    d = df.copy()
    d = d[d["DT_INI_EXERC"].str[5:10] == "01-01"]  # só linhas acumuladas desde janeiro
    ult = d.groupby("CNPJ_CIA")["DT_REFER"].transform("max")
    d = d[d["DT_REFER"] == ult]
    ordem = d["ORDEM_EXERC"].str.upper()
    atual = d[ordem.str.contains("LTIMO") & ~ordem.str.contains("PEN")].groupby("CNPJ_CIA")["V"].sum()
    ant = d[ordem.str.contains("PEN")].groupby("CNPJ_CIA")["V"].sum()
    ref = d.groupby("CNPJ_CIA")["DT_REFER"].max()
    return pd.DataFrame({"DT_REFER": ref, "atual": atual, "anterior": ant}).reset_index()


def doze_meses(dfp_ano: pd.DataFrame, itr_acum: pd.DataFrame, ano_dfp: int) -> pd.DataFrame:
    """12 meses = ano fechado + acumulado do ano atual − mesmo período do ano anterior."""
    a = dfp_ano.rename(columns={"V": "ano", "DT_REFER": "dt_dfp"})
    m = a.merge(itr_acum, on="CNPJ_CIA", how="outer")
    for c in ("ano", "atual", "anterior"):
        m[c] = pd.to_numeric(m[c], errors="coerce")
    tem_itr = m["atual"].notna() & (m["DT_REFER"].astype(str).str[:4] == str(ano_dfp + 1))
    # a CVM às vezes publica zerado o ano fechado ou o comparativo do ano anterior;
    # nesse caso o acumulado do ano é anualizado e a empresa vai para conferência
    incompleto = tem_itr & ((m["ano"].fillna(0) == 0) | (m["anterior"].fillna(0) == 0)) & (m["atual"].fillna(0) != 0)
    m["v12"] = m["ano"].where(m["ano"].fillna(0) != 0)
    m.loc[tem_itr, "v12"] = m["ano"] + m["atual"] - m["anterior"]
    meses = pd.to_numeric(m["DT_REFER"].str[5:7], errors="coerce")
    if incompleto.any():
        m.loc[incompleto, "v12"] = pd.to_numeric(m.loc[incompleto, "atual"]) * 12 / meses[incompleto]
    m["metodo"] = "12 meses"
    m.loc[~tem_itr, "metodo"] = "ano fechado"
    m.loc[incompleto, "metodo"] = "anualizado (CVM sem comparativo)"
    m["dt"] = m["dt_dfp"]
    m.loc[tem_itr, "dt"] = m["DT_REFER"]
    return m[["CNPJ_CIA", "v12", "dt", "ano", "atual", "anterior", "metodo"]]



# ---------------------------------------------------------------- classificação
CVM_SETOR = [
    ("energia el", "energia"), ("constru", "constr"), ("metalurgia", "mineracao"), ("extra", "mineracao"),
    ("com\u00e9rcio", "varejo"), ("bancos", "banco"), ("intermedia", "banco"), ("cr\u00e9dito imob", "banco"),
    ("securitiza", "banco"), ("arrendamento", "banco"), ("seguradoras", "seguro"),
    ("m\u00e1q", "industria"), ("t\u00eaxtil", "industria"), ("petroqu", "industria"), ("qu\u00edmica", "industria"),
    ("embalagens", "industria"), ("gr\u00e1ficas", "industria"), ("sem setor", "holding"),
    ("transporte", "logistica"), ("telecom", "telecom"), ("alimentos", "agro"), ("agricultura", "agro"),
    ("pesca", "agro"), ("hospedagem", "holding"), ("educa", "educ"), ("saneamento", "saneam"),
    ("papel", "papel"), ("reflorest", "papel"), ("brinquedos", "varejo"), ("farmac", "farma"),
    ("comunica\u00e7\u00e3o e inform", "digital"), ("servi\u00e7os m\u00e9dicos", "saude"), ("petr\u00f3leo", "petroleo"),
    ("bebidas", "bebida"), ("servi\u00e7os em geral", "servico"),
]


def classificar(base: pd.DataFrame) -> pd.DataFrame:
    pasta = Path(__file__).resolve().parent
    cls = pd.read_csv(pasta / "classificacao.csv", dtype=str).fillna("")
    sets = pd.read_csv(pasta / "setores.csv", dtype=str).fillna("").set_index("setor")
    por_ticker = {r.chave: r for r in cls[cls.tipo == "ticker"].itertuples()}
    por_prefixo = {r.chave: r for r in cls[cls.tipo == "prefixo"].itertuples()}
    for r in cls[cls.tipo == "ticker"].itertuples():
        if r.setor:
            por_prefixo.setdefault(r.chave[:4], r)
    out = []
    for t, sat in zip(base["ticker"], base["SETOR_ATIV"].fillna("")):
        rt, rp = por_ticker.get(t), por_prefixo.get(t[:4])
        setor = (rt.setor if rt is not None and rt.setor else "") or (rp.setor if rp is not None else "")
        gov = (rt.gov if rt is not None else "") or (rp.gov if rp is not None else "") or "0"
        origem = "manual" if setor else ""
        if not setor:
            low = sat.lower()
            setor = next((k for chave, k in CVM_SETOR if chave in low), "holding")
            origem = "setor da CVM"
        nome, rec, corte = sets.loc[setor, ["nome", "recorrencia", "corte"]]
        out.append((setor, nome, float(rec), corte, float(gov), origem))
    c = pd.DataFrame(out, columns=["setor_chave", "setor", "recorrencia", "corte_setor", "gov", "setor_origem"], index=base.index)
    return pd.concat([base, c], axis=1)


def emprestimos(bpp: pd.DataFrame) -> pd.Series:
    """Empréstimos, financiamentos e debêntures (curto + longo prazo) do balanço mais recente.
    Procura pela descrição em qualquer nível de 2.01/2.02 e soma só as contas mais altas, sem dupla contagem."""
    if bpp.empty:
        return pd.Series(dtype=float)
    d = bpp[bpp["ORDEM_EXERC"].str.upper().str.contains("LTIMO") & ~bpp["ORDEM_EXERC"].str.upper().str.contains("PEN")]
    ds = d["DS_CONTA"].str.lower().fillna("")
    d = d[d["CD_CONTA"].str.match(r"^2\.0[12]\.") & ds.str.contains(r"empr[eé]stimo|financiamento|deb[eê]nture")
          & ~ds.str.contains("arrendamento") & ~ds.str.contains("receber") & ~ds.str.contains("partes relacionadas")].copy()
    d = d[d["DT_REFER"] == d.groupby("CNPJ_CIA")["DT_REFER"].transform("max")]
    d["V"] = valor(d)
    partes = []
    for cnpj, g in d.groupby("CNPJ_CIA"):
        codigos = set(g["CD_CONTA"])
        partes.append(g[[not any(c != o and c.startswith(o + ".") for o in codigos) for c in g["CD_CONTA"]]])
    if not partes:
        return pd.Series(dtype=float)
    return pd.concat(partes).groupby("CNPJ_CIA")["V"].sum()


def arrendamentos(bpp: pd.DataFrame) -> pd.Series:
    """Passivo de arrendamento (IFRS 16) no balanço mais recente, sem contar a mesma conta duas vezes."""
    if bpp.empty:
        return pd.Series(dtype=float)
    d = bpp[bpp["ORDEM_EXERC"].str.upper().str.contains("LTIMO") & ~bpp["ORDEM_EXERC"].str.upper().str.contains("PEN")]
    d = d[d["CD_CONTA"].str.match(r"^2\.0[12]\.") & d["DS_CONTA"].str.lower().fillna("").str.contains("arrendamento")
          & ~d["DS_CONTA"].str.lower().fillna("").str.contains("receber")].copy()
    d = d[d["DT_REFER"] == d.groupby("CNPJ_CIA")["DT_REFER"].transform("max")]
    d["V"] = valor(d)
    escolhidas = []
    for cnpj, g in d.groupby("CNPJ_CIA"):
        codigos = set(g["CD_CONTA"])
        # fica só com as contas cujo "pai" não foi também escolhido
        g = g[[not any(c != o and c.startswith(o + ".") for o in codigos) for c in g["CD_CONTA"]]]
        escolhidas.append(g)
    if not escolhidas:
        return pd.Series(dtype=float)
    return pd.concat(escolhidas).groupby("CNPJ_CIA")["V"].sum()


def depreciacao(dfc_df: pd.DataFrame) -> pd.DataFrame:
    """Depreciação e amortização do fluxo de caixa operacional (6.01.01.xx)."""
    if dfc_df.empty:
        return dfc_df
    ds = dfc_df["DS_CONTA"].str.lower().fillna("")
    d = dfc_df[dfc_df["CD_CONTA"].str.startswith("6.01.01.") & (ds.str.contains("deprecia") | ds.str.contains("amortiza"))
               & ~ds.str.contains("custo de transa") & ~ds.str.contains("des[aá]gio")].copy()
    d["V"] = valor(d).abs()
    return d.groupby(["CNPJ_CIA", "DT_REFER", "DT_INI_EXERC", "DT_FIM_EXERC", "ORDEM_EXERC"], as_index=False)["V"].sum()


def dva_linhas(dva: pd.DataFrame, codigos_mais, codigos_menos=()) -> pd.DataFrame:
    """Soma de contas da DVA (com sinal) por período, no formato usado por anual()/acumulado_ano()."""
    if dva.empty:
        return dva
    chaves = ["CNPJ_CIA", "DT_REFER", "DT_INI_EXERC", "DT_FIM_EXERC", "ORDEM_EXERC"]
    d = dva[dva["CD_CONTA"].isin(list(codigos_mais) + list(codigos_menos))].copy()
    d["V"] = valor(d) * d["CD_CONTA"].map(lambda c: -1.0 if c in codigos_menos else 1.0)
    return d.groupby(chaves, as_index=False, dropna=False)["V"].sum()


def conta_exata(df: pd.DataFrame, codigos) -> pd.DataFrame:
    if df.empty:
        return df
    d = df[df["CD_CONTA"].isin(codigos)].copy()
    d["V"] = valor(d)
    return d.groupby(["CNPJ_CIA", "DT_REFER", "DT_INI_EXERC", "DT_FIM_EXERC", "ORDEM_EXERC"], as_index=False, dropna=False)["V"].sum()


def saldo_recente(df: pd.DataFrame, codigos) -> pd.Series:
    """Soma das contas do balanço mais recente (ordem ÚLTIMO) por empresa."""
    if df.empty:
        return pd.Series(dtype=float)
    d = df[df["CD_CONTA"].isin(codigos) & df["ORDEM_EXERC"].str.upper().str.contains("LTIMO") & ~df["ORDEM_EXERC"].str.upper().str.contains("PEN")].copy()
    d["V"] = valor(d)
    d = d[d["DT_REFER"] == d.groupby("CNPJ_CIA")["DT_REFER"].transform("max")]
    return d.groupby("CNPJ_CIA")["V"].sum()


# ---------------------------------------------------------------- correções documentadas
def _correcoes():
    arq = Path(__file__).resolve().parent / "correcoes.csv"
    out = {}
    if arq.exists():
        for r in pd.read_csv(arq, dtype=str).itertuples():
            out.setdefault(r.campo, {})[r.cnpj] = float(r.valor)
    return out


CORRECOES = _correcoes()


# ---------------------------------------------------------------- principal
def main() -> int:
    hoje = date.today()
    ano_itr = hoje.year
    print("Cadastro...")
    cad = ler_csv(baixar(f"{BASE}/CAD/DADOS/cad_cia_aberta.csv"))
    cad = cad[cad["SIT"].str.upper().eq("ATIVO")]

    print("Códigos de negociação (FCA)...")
    vm = pd.DataFrame()
    for ano in (ano_itr, ano_itr - 1):
        z = abrir_zip(f"{BASE}/DOC/FCA/DADOS/fca_cia_aberta_{ano}.zip")
        if z:
            vm = tabela(z, "valor_mobiliario")
            if not vm.empty:
                break
    vm = vm[vm["Codigo_Negociacao"].notna() & vm["Mercado"].fillna("").str.contains("Bolsa", case=False)]
    vm = vm[vm["Data_Fim_Negociacao"].isna() | (vm["Data_Fim_Negociacao"] >= hoje.isoformat())]
    vm["Codigo_Negociacao"] = vm["Codigo_Negociacao"].str.strip().str.upper()
    vm = vm[vm["Codigo_Negociacao"].str.match(r"^[A-Z0-9]{4}\d{1,2}$") & vm["Codigo_Negociacao"].str[:4].str.contains("[A-Z]")]
    vm = vm.sort_values("Data_Referencia").drop_duplicates(["Codigo_Negociacao"], keep="last")
    vm = vm.rename(columns={"CNPJ_Companhia": "CNPJ_CIA", "Codigo_Negociacao": "ticker", "Segmento": "segmento"})

    # DFP: último ano disponível
    dfp, ano_dfp = None, None
    for ano in (ano_itr - 1, ano_itr - 2):
        dfp = abrir_zip(f"{BASE}/DOC/DFP/DADOS/dfp_cia_aberta_{ano}.zip")
        if dfp:
            ano_dfp = ano
            break
    itr = abrir_zip(f"{BASE}/DOC/ITR/DADOS/itr_cia_aberta_{ano_itr}.zip")
    if dfp is None:
        print("DFP não encontrado", file=sys.stderr)
        return 1
    print(f"DFP {ano_dfp}, ITR {ano_itr if itr else 'indisponível'}")

    def carregar(z, trecho_con, trecho_ind):
        con = ultima_versao(tabela(z, trecho_con)) if z else pd.DataFrame()
        ind = ultima_versao(tabela(z, trecho_ind)) if z else pd.DataFrame()
        if ind.empty:
            return con
        # empresas sem demonstração consolidada usam a individual
        faltam = ~ind["CNPJ_CIA"].isin(set(con["CNPJ_CIA"])) if not con.empty else slice(None)
        return pd.concat([con, ind[faltam]])

    # lucro
    lucro_dfp = lucro_controladora(carregar(dfp, "_DRE_con_", "_DRE_ind_"))
    lucro_itr = lucro_controladora(carregar(itr, "_DRE_con_", "_DRE_ind_")) if itr else pd.DataFrame()
    dva_dfp = carregar(dfp, "_DVA_con_", "_DVA_ind_")
    dva_itr = carregar(itr, "_DVA_con_", "_DVA_ind_") if itr else pd.DataFrame()
    # lucro pela DVA = remuneração do capital próprio menos a parte retida dos não controladores
    luc_dva_dfp = dva_linhas(dva_dfp, ["7.08.04"], ["7.08.04.04"])
    luc_dva_itr = dva_linhas(dva_itr, ["7.08.04"], ["7.08.04.04"])
    a_dre, a_dva = anual(lucro_dfp), anual(luc_dva_dfp)
    q_dre, q_dva = acumulado_ano(lucro_itr), acumulado_ano(luc_dva_itr)

    def completar(principal, reserva, cols):
        if reserva.empty or "CNPJ_CIA" not in reserva.columns:
            return principal, pd.Series(dtype=bool)
        m = principal.merge(reserva, on="CNPJ_CIA", how="outer", suffixes=("", "_r"))
        usado = pd.Series(False, index=m.index)
        for c in cols:
            vazio = m[c].isna() | (pd.to_numeric(m[c], errors="coerce") == 0)
            troca = vazio & m[c + "_r"].notna() & (pd.to_numeric(m[c + "_r"], errors="coerce") != 0)
            m.loc[troca, c] = m.loc[troca, c + "_r"]
            usado |= troca
        if "DT_REFER_r" in m:
            m["DT_REFER"] = m["DT_REFER"].fillna(m["DT_REFER_r"])
        m["_dva"] = usado
        return m[[c for c in principal.columns] + ["_dva"]], m.set_index("CNPJ_CIA")["_dva"]

    a_fin, usou_a = completar(a_dre, a_dva, ["V"])
    q_fin, usou_q = completar(q_dre, q_dva, ["atual", "anterior"])
    l12 = doze_meses(a_fin.drop(columns="_dva", errors="ignore"), q_fin.drop(columns="_dva", errors="ignore"), ano_dfp).rename(columns={"v12": "lucro_12m", "dt": "dt_balanco", "ano": "lucro_ano_fechado", "atual": "lucro_acum_ano", "anterior": "lucro_acum_ano_ant", "metodo": "metodo_lucro"})
    # histórico em outro CNPJ da mesma empresa (reorganização): mesmo nome, ano anterior
    l12["historico_outro_cnpj"] = False
    falta = l12["metodo_lucro"].astype(str).str.startswith("anualizado") | l12["lucro_ano_fechado"].isna() | (l12["lucro_ano_fechado"] == 0)
    if falta.any() and not lucro_itr.empty:
        norm = lambda x: "".join(ch for ch in str(x).upper() if ch.isalnum())
        nomes = pd.concat([lucro_dfp[["CNPJ_CIA", "DENOM_CIA"]], lucro_itr[["CNPJ_CIA", "DENOM_CIA"]]]).drop_duplicates("CNPJ_CIA")
        nome_de = dict(zip(nomes["CNPJ_CIA"], nomes["DENOM_CIA"].map(norm)))
        itr_ant = abrir_zip(f"{BASE}/DOC/ITR/DADOS/itr_cia_aberta_{ano_itr - 1}.zip")
        q_ant = acumulado_ano(lucro_controladora(carregar(itr_ant, "_DRE_con_", "_DRE_ind_"))) if itr_ant else pd.DataFrame(columns=["CNPJ_CIA", "DT_REFER", "atual"])
        ano_por_nome, ant_por_nome = {}, {}
        for r in a_dre.itertuples():
            if pd.notna(r.V) and r.V != 0:
                ano_por_nome.setdefault(nome_de.get(r.CNPJ_CIA), (r.CNPJ_CIA, r.V))
        for r in q_ant.itertuples():
            if pd.notna(r.atual) and r.atual != 0:
                ant_por_nome.setdefault(nome_de.get(r.CNPJ_CIA), (r.CNPJ_CIA, r.DT_REFER, r.atual))
        for i in l12[falta].index:
            cnpj = l12.at[i, "CNPJ_CIA"]; nm = nome_de.get(cnpj)
            atual = l12.at[i, "lucro_acum_ano"]; dt = str(l12.at[i, "dt_balanco"])
            if nm is None or pd.isna(atual):
                continue
            a = ano_por_nome.get(nm); b = ant_por_nome.get(nm)
            if a and a[0] == cnpj:
                a = None
            if cnpj in CORRECOES.get("lucro_ano_fechado", {}):
                a = (cnpj, CORRECOES["lucro_ano_fechado"][cnpj])
            if a and b and str(b[1])[5:10] == dt[5:10]:
                l12.at[i, "lucro_ano_fechado"] = a[1]
                l12.at[i, "lucro_acum_ano_ant"] = b[2]
                l12.at[i, "lucro_12m"] = a[1] + atual - b[2]
                l12.at[i, "metodo_lucro"] = "12 meses"
                l12.at[i, "historico_outro_cnpj"] = True
                if cnpj in CORRECOES.get("lucro_ano_fechado", {}):
                    l12.at[i, "metodo_lucro"] = "12 meses (ano fechado do release, CVM zerada)"
    usou = pd.concat([usou_a, usou_q]).groupby(level=0).any() if len(usou_a) or len(usou_q) else pd.Series(dtype=bool)
    l12["lucro_pela_dva"] = l12["CNPJ_CIA"].map(usou).fillna(False)
    # conferência: lucro consolidado total da DRE (3.11) contra a remuneração do capital próprio da DVA (7.08.04)
    tot_dre = anual(conta_exata(carregar(dfp, "_DRE_con_", "_DRE_ind_"), ["3.11"]))
    tot_dva = anual(dva_linhas(dva_dfp, ["7.08.04"]))
    comp = tot_dre.merge(tot_dva, on="CNPJ_CIA", suffixes=("", "_dva")) if not tot_dva.empty else pd.DataFrame(columns=["CNPJ_CIA", "V", "V_dva"])
    diverge = comp[(comp["V"].abs() > 0) & (comp["V_dva"].abs() > 0) & ((comp["V"] - comp["V_dva"]).abs() > 0.10 * comp["V"].abs()) & ((comp["V"] - comp["V_dva"]).abs() > 5e6)]["CNPJ_CIA"]
    l12["lucro_dre_dva_diverge"] = l12["CNPJ_CIA"].isin(set(diverge))

    # dividendos (DFC método direto ou indireto)
    def dfc(z):
        if not z:
            return pd.DataFrame()
        partes = [ultima_versao(tabela(z, t)) for t in ("_DFC_MI_con_", "_DFC_MD_con_", "_DFC_MI_ind_", "_DFC_MD_ind_")]
        partes = [p for p in partes if not p.empty]
        if not partes:
            return pd.DataFrame()
        todas = pd.concat(partes)
        return todas.drop_duplicates(["CNPJ_CIA", "DT_REFER", "CD_CONTA", "DT_INI_EXERC", "ORDEM_EXERC"])
    dv_dfp = dividendos_pagos(dfc(dfp))
    dv_itr = dividendos_pagos(dfc(itr))
    d_pago = doze_meses(anual(dv_dfp), acumulado_ano(dv_itr), ano_dfp).rename(columns={"v12": "div_pago_12m"})[["CNPJ_CIA", "div_pago_12m"]]
    dd_dfp = dva_linhas(dva_dfp, ["7.08.04.01", "7.08.04.02"])
    dd_itr = dva_linhas(dva_itr, ["7.08.04.01", "7.08.04.02"])
    d_decl = doze_meses(anual(dd_dfp), acumulado_ano(dd_itr), ano_dfp).rename(columns={"v12": "div_declarado_12m"})[["CNPJ_CIA", "div_declarado_12m"]]
    d12 = d_pago.merge(d_decl, on="CNPJ_CIA", how="outer")
    for c in ("div_pago_12m", "div_declarado_12m"):
        d12[c] = pd.to_numeric(d12[c], errors="coerce")
    # dividendo do período (declarado sobre o lucro) é o que conta; sem DVA, usa o que foi pago
    d12["div_12m"] = d12["div_declarado_12m"].where(d12["div_declarado_12m"].fillna(0) > 0, d12["div_pago_12m"])
    d12["fonte_dividendo"] = "declarado (DVA)"
    d12.loc[~(d12["div_declarado_12m"].fillna(0) > 0), "fonte_dividendo"] = "pago (fluxo de caixa)"
    # auditoria: lucro do DFP e linhas de financiamento (6.03) e DVA de remuneração do capital
    lucro_dfp[["CNPJ_CIA", "DT_REFER", "ORDEM_EXERC", "DT_INI_EXERC", "DT_FIM_EXERC", "CD_CONTA", "DS_CONTA", "V"]].to_csv(OUT / "auditoria_lucro_dfp.csv", index=False)
    for nome, z in (("dfp", dfp), ("itr", itr)):
        f = dfc(z)
        if not f.empty:
            f = f[f["CD_CONTA"].str.startswith("6.03")]
            f = f[f["DT_REFER"] == f.groupby("CNPJ_CIA")["DT_REFER"].transform("max")]
            f.assign(V=valor(f))[["CNPJ_CIA", "DT_REFER", "ORDEM_EXERC", "DT_INI_EXERC", "CD_CONTA", "DS_CONTA", "V"]].to_csv(OUT / f"auditoria_dfc603_{nome}.csv", index=False)
        dva = carregar(z, "_DVA_con_", "_DVA_ind_") if z else pd.DataFrame()
        if not dva.empty:
            dva = dva[dva["CD_CONTA"].str.startswith("7.08.04") | dva["CD_CONTA"].str.startswith("7.08.03")]
            dva = dva[dva["DT_REFER"] == dva.groupby("CNPJ_CIA")["DT_REFER"].transform("max")]
            dva.assign(V=valor(dva))[["CNPJ_CIA", "DT_REFER", "ORDEM_EXERC", "DT_INI_EXERC", "CD_CONTA", "DS_CONTA", "V"]].to_csv(OUT / f"auditoria_dva_{nome}.csv", index=False)
    # registro das linhas usadas, para auditoria
    aud = lucro_itr[lucro_itr["CNPJ_CIA"].isin(set(vm["CNPJ_CIA"]))] if not lucro_itr.empty else lucro_itr
    if not aud.empty:
        aud[["CNPJ_CIA", "DT_REFER", "ORDEM_EXERC", "DT_INI_EXERC", "DT_FIM_EXERC", "CD_CONTA", "DS_CONTA", "V"]].to_csv(OUT / "auditoria_lucro_itr.csv", index=False)

    # patrimônio (o mais recente entre ITR e DFP)
    pls = [pl_controladora(carregar(z, "_BPP_con_", "_BPP_ind_")) for z in (itr, dfp) if z]
    pl = pd.concat(pls).sort_values("DT_REFER").groupby("CNPJ_CIA", as_index=False).last()[["CNPJ_CIA", "pl", "pl_total"]]

    # receita de 12 meses (conta 3.01) e crescimento em 5 anos
    rec_dfp = conta_exata(carregar(dfp, "_DRE_con_", "_DRE_ind_"), ["3.01"])
    rec_itr = conta_exata(carregar(itr, "_DRE_con_", "_DRE_ind_"), ["3.01"]) if itr else pd.DataFrame()
    r12 = doze_meses(anual(rec_dfp), acumulado_ano(rec_itr), ano_dfp).rename(columns={"v12": "receita_12m"})[["CNPJ_CIA", "receita_12m"]]
    rec_ano = anual(rec_dfp).set_index("CNPJ_CIA")["V"]
    dfp5 = abrir_zip(f"{BASE}/DOC/DFP/DADOS/dfp_cia_aberta_{ano_dfp - 5}.zip")
    cresc = pd.Series(dtype=float)
    if dfp5:
        rec5 = anual(conta_exata(carregar(dfp5, "_DRE_con_", "_DRE_ind_"), ["3.01"])).set_index("CNPJ_CIA")["V"]
        j = pd.concat([rec_ano.rename("a"), rec5.rename("b")], axis=1).dropna()
        j = j[(j["a"] > 0) & (j["b"] > 0)]
        cresc = 100 * ((j["a"] / j["b"]) ** (1 / 5) - 1)
    cr = cresc.rename("cresc_receita_5a").reset_index().rename(columns={"index": "CNPJ_CIA"})
    # histórico anual do lucro da controladora (6 exercícios, DFPs de ano_dfp, ano_dfp-2 e ano_dfp-4; cada uma traz o ano e o anterior)
    hist, hist_dva = {}, {}

    def por_ano(df):
        if df is None or df.empty:
            return {}
        x = df.assign(ano=pd.to_datetime(df["DT_FIM_EXERC"], errors="coerce").dt.year)
        dias = (pd.to_datetime(x["DT_FIM_EXERC"], errors="coerce") - pd.to_datetime(x["DT_INI_EXERC"], errors="coerce")).dt.days
        x = x[dias > 300]
        return {(c, int(an)): v for (c, an), v in x.groupby(["CNPJ_CIA", "ano"])["V"].last().items() if pd.notna(v) and v != 0}

    for k, ano_h in enumerate((ano_dfp, ano_dfp - 2, ano_dfp - 4)):
        zh = dfp if k == 0 else abrir_zip(f"{BASE}/DOC/DFP/DADOS/dfp_cia_aberta_{ano_h}.zip")
        if not zh:
            continue
        # zero na CVM é falha de preenchimento, não lucro zero; a DFP mais nova (reapresentada) vale
        for key, v in por_ano(lucro_controladora(carregar(zh, "_DRE_con_", "_DRE_ind_"))).items():
            hist.setdefault(key, v)
        for key, v in por_ano(dva_linhas(carregar(zh, "_DVA_con_", "_DVA_ind_"), ["7.08.04"], ["7.08.04.04"])).items():
            hist_dva.setdefault(key, v)
    anos_h = [ano_dfp - i for i in range(6)]
    cnpjs = sorted({c for c, _ in hist} | {c for c, _ in hist_dva})
    linhas = []
    for c in cnpjs:
        vals, origem = [], []
        for an in anos_h:
            manual = CORRECOES.get(f"lucro_{an}", {}).get(c)
            if manual is None and an == ano_dfp:
                manual = CORRECOES.get("lucro_ano_fechado", {}).get(c)
            if manual is not None:
                vals.append(manual); origem.append("manual")
            elif (c, an) in hist:
                vals.append(hist[(c, an)]); origem.append("dre")
            elif (c, an) in hist_dva:
                vals.append(hist_dva[(c, an)]); origem.append("dva")
            else:
                vals.append(float("nan")); origem.append("")
        # anos ainda vazios entre anos conhecidos: estimados pela média dos vizinhos (marcados com *)
        conhecidos = [i for i, v in enumerate(vals) if pd.notna(v)]
        if conhecidos:
            for i in range(min(conhecidos), max(conhecidos) + 1):
                if pd.isna(vals[i]):
                    antes = max(j for j in conhecidos if j < i)
                    depois = min(j for j in conhecidos if j > i)
                    vals[i] = vals[antes] + (vals[depois] - vals[antes]) * (i - antes) / (depois - antes)
                    origem[i] = "estimado"
        reg = {"CNPJ_CIA": c}
        for i, v in enumerate(vals):
            reg[f"_y{i}"] = v
        reg["lucro_hist"] = ";".join(f"{anos_h[i]}:{round(vals[i] / 1e6, 1)}{'*' if origem[i] in ('estimado', 'manual') else ''}" for i in range(5, -1, -1) if pd.notna(vals[i]))
        reg["lucro_anos_estimados"] = sum(o in ("estimado", "manual") for o in origem)
        linhas.append(reg)
    hw = pd.DataFrame(linhas).set_index("CNPJ_CIA") if linhas else pd.DataFrame(columns=[f"_y{i}" for i in range(6)] + ["lucro_hist", "lucro_anos_estimados"])
    cr = cr.merge(hw.reset_index(), on="CNPJ_CIA", how="outer")

    # histórico longo (até 10 exercícios) para normalizar a rentabilidade, como Graham e Shiller:
    # ROE de cada ano = lucro da controladora ÷ patrimônio médio do ano; média dos anos disponíveis (empresas mais novas usam todos os anos que existem).
    try:
        lucro10, pl_fim, rec10 = dict(hist), {}, {}
        for ano_h in range(ano_dfp, ano_dfp - 10, -2):
            zh = dfp if ano_h == ano_dfp else abrir_zip(f"{BASE}/DOC/DFP/DADOS/dfp_cia_aberta_{ano_h}.zip")
            if not zh:
                continue
            dre_h = carregar(zh, "_DRE_con_", "_DRE_ind_")
            for key, v in por_ano(lucro_controladora(dre_h)).items():
                lucro10.setdefault(key, v)
            for key, v in por_ano(conta_exata(dre_h, ["3.01"])).items():
                rec10.setdefault(key, v)
            bpp_h = carregar(zh, "_BPP_con_", "_BPP_ind_")
            if not bpp_h.empty:
                d = bpp_h.copy()
                d["V"] = valor(d)
                ds = d["DS_CONTA"].str.lower().fillna("")
                tot = d[ds.str.contains("patrim[oô]nio l[ií]quido") & d["CD_CONTA"].str.match(r"^2\.\d{2}$")]
                mi = d[ds.str.contains("n[aã]o controlador") & d["CD_CONTA"].str.match(r"^2\.\d{2}\.\d{2}$")]
                fim_t = pd.to_datetime(tot["DT_FIM_EXERC"], errors="coerce").dt.year
                fim_m = pd.to_datetime(mi["DT_FIM_EXERC"], errors="coerce").dt.year
                t = tot.assign(ano=fim_t).groupby(["CNPJ_CIA", "ano"])["V"].first()
                m = mi.assign(ano=fim_m).groupby(["CNPJ_CIA", "ano"])["V"].first()
                for (c, an), v in t.items():
                    if pd.notna(an) and pd.notna(v):
                        pl_fim.setdefault((c, int(an)), v - (m.get((c, an), 0) if pd.notna(m.get((c, an), 0)) else 0))
        # nos 6 anos recentes vale o histórico já tratado (DVA, correções manuais e estimativas)
        for reg in linhas:
            for i in range(6):
                v = reg.get(f"_y{i}")
                if v is not None and pd.notna(v):
                    lucro10[(reg["CNPJ_CIA"], anos_h[i])] = v
        anos10 = list(range(ano_dfp - 9, ano_dfp + 1))
        lin10 = []
        for c in sorted({c for c, _ in lucro10}):
            roes, margens, partes = [], [], []
            for an in anos10:
                lu = lucro10.get((c, an))
                if lu is None or pd.isna(lu):
                    continue
                p1, p0 = pl_fim.get((c, an)), pl_fim.get((c, an - 1))
                plm = (p1 + p0) / 2 if (p1 and p0 and p1 > 0 and p0 > 0) else (p1 if p1 and p1 > 0 else None)
                if not plm:  # patrimônio do ano faltando na CVM: usa o mais próximo (até 2 anos) ou o atual
                    for dlt in (-1, 1, -2, 2):
                        pv = pl_fim.get((c, an + dlt))
                        if pv and pv > 0:
                            plm = pv
                            break
                if plm:
                    roes.append(lu / plm)
                rc = rec10.get((c, an))
                if rc and rc > 0:
                    margens.append(lu / rc)
                partes.append(f"{an}:{round(lu / 1e6, 1)}" + (f"/{round(100 * lu / plm, 1)}%" if plm else ""))
            lin10.append({"CNPJ_CIA": c, "roe_medio_10a": 100 * sum(roes) / len(roes) if roes else float("nan"),
                          "anos_roe_10a": len(roes), "margem_media_10a": 100 * sum(margens) / len(margens) if margens else float("nan"),
                          "hist_10a": ";".join(partes)})
        h10 = pd.DataFrame(lin10)
        if not h10.empty:
            cr = cr.merge(h10, on="CNPJ_CIA", how="left")
    except Exception as e:  # o histórico longo é complementar: se falhar, o resto do arquivo sai igual
        print(f"Histórico de 10 anos indisponível: {e}", file=sys.stderr)

    # dívida líquida = empréstimos (2.01.04 + 2.02.01) − caixa e aplicações (1.01.01 + 1.01.02)
    def balanco(trecho_con, trecho_ind):
        partes = [carregar(z, trecho_con, trecho_ind) for z in (itr, dfp) if z]
        partes = [p for p in partes if not p.empty]
        return pd.concat(partes) if partes else pd.DataFrame()
    bpp_all, bpa_all = balanco("_BPP_con_", "_BPP_ind_"), balanco("_BPA_con_", "_BPA_ind_")
    divida = emprestimos(bpp_all)
    caixa = saldo_recente(bpa_all, ["1.01.01", "1.01.02"])
    arrend = arrendamentos(bpp_all)
    if not bpa_all.empty:
        a = bpa_all[bpa_all["CD_CONTA"].str.startswith("1.02") & bpa_all["DS_CONTA"].str.lower().fillna("").str.contains("aplica")]
        a = a[a["DT_REFER"] == a.groupby("CNPJ_CIA")["DT_REFER"].transform("max")]
        a.assign(V=valor(a))[["CNPJ_CIA", "DT_REFER", "ORDEM_EXERC", "CD_CONTA", "DS_CONTA", "V"]].to_csv(OUT / "auditoria_aplicacoes_lp.csv", index=False)
    idx = divida.index.union(caixa.index).union(arrend.index)
    dl = pd.DataFrame({
        "divida_bruta": divida.reindex(idx).fillna(0),
        "arrendamentos": arrend.reindex(idx).fillna(0),
        "caixa": caixa.reindex(idx).fillna(0),
    })
    dl["divida_liquida"] = dl["divida_bruta"] + dl["arrendamentos"] - dl["caixa"]
    dl = dl.rename_axis("CNPJ_CIA").reset_index()

    # EBITDA de 12 meses = resultado antes do financeiro (3.05) + depreciação e amortização (DFC)
    ebit_dfp = conta_exata(carregar(dfp, "_DRE_con_", "_DRE_ind_"), ["3.05"])
    ebit_itr = conta_exata(carregar(itr, "_DRE_con_", "_DRE_ind_"), ["3.05"]) if itr else pd.DataFrame()
    e12 = doze_meses(anual(ebit_dfp), acumulado_ano(ebit_itr), ano_dfp).rename(columns={"v12": "ebit_12m"})[["CNPJ_CIA", "ebit_12m"]]
    da12 = doze_meses(anual(depreciacao(dfc(dfp))), acumulado_ano(depreciacao(dfc(itr))), ano_dfp).rename(columns={"v12": "da_12m"})[["CNPJ_CIA", "da_12m"]]
    dl = dl.merge(e12, on="CNPJ_CIA", how="outer").merge(da12, on="CNPJ_CIA", how="left")
    dl["ebitda_12m"] = dl["ebit_12m"] + dl["da_12m"].fillna(0)

    # ações
    caps = [tabela(z, "composicao_capital") for z in (itr, dfp) if z]
    acoes = acoes_em_circulacao(pd.concat([c for c in caps if not c.empty]))[["CNPJ_CIA", "acoes"]]

    base = (cad[["CNPJ_CIA", "CD_CVM", "DENOM_SOCIAL", "DENOM_COMERC", "SETOR_ATIV"]]
            .merge(vm[["CNPJ_CIA", "ticker", "segmento"]], on="CNPJ_CIA", how="inner")
            .merge(l12, on="CNPJ_CIA", how="left")
            .merge(d12, on="CNPJ_CIA", how="left")
            .merge(pl, on="CNPJ_CIA", how="left")
            .merge(acoes, on="CNPJ_CIA", how="left")
            .merge(r12, on="CNPJ_CIA", how="left")
            .merge(cr, on="CNPJ_CIA", how="left")
            .merge(dl, on="CNPJ_CIA", how="left"))
    base = classificar(base)
    financeiro = base["setor_chave"].isin(["banco", "seguro", "bolsa"])
    for c in ("divida_liquida", "divida_bruta", "arrendamentos", "caixa"):
        base.loc[financeiro, c] = 0.0
    base["div_liq_pl"] = base["divida_liquida"] / base["pl"]
    base["div_liq_ebitda"] = base["divida_liquida"] / base["ebitda_12m"]
    base.loc[financeiro | (base["ebitda_12m"] <= 0), "div_liq_ebitda"] = float("nan")

    escala_mil = (base["acoes"] > 0) & ((base["pl"] / base["acoes"]).abs() > 1000)
    base.loc[escala_mil, "acoes"] = base.loc[escala_mil, "acoes"] * 1000
    base["acoes_em_mil_na_cvm"] = escala_mil
    base = base.drop_duplicates("ticker")
    base["lpa"] = base["lucro_12m"] / base["acoes"]
    base["vpa"] = base["pl"] / base["acoes"]
    base["dpa_12m"] = base["div_12m"] / base["acoes"]
    base["dpa_pago_12m"] = base["div_pago_12m"] / base["acoes"]
    base["roe"] = 100 * base["lucro_12m"] / base["pl"]
    # Graham: lucro médio de 3 anos (12 meses + 2 últimos exercícios fechados)
    tres = base[["lucro_12m", "_y0", "_y1"]]
    base["lucro_medio_3a"] = tres.mean(axis=1).where(tres.notna().all(axis=1))
    # crescimento do lucro em 5 anos: inclinação da reta sobre os 6 exercícios (prejuízos entram na conta), dividida pelo lucro médio
    ys = base[[f"_y{i}" for i in range(5, -1, -1)]]
    xs = pd.Series(range(6), index=ys.columns, dtype=float)

    def inclinacao(r):
        v = r.dropna()
        if len(v) < 4:
            return float("nan")
        x = xs[v.index]
        media = v.mean()
        if media <= 0:
            return 0.0
        b_ = ((x - x.mean()) * (v - media)).sum() / ((x - x.mean()) ** 2).sum()
        return 100 * b_ / media
    base["cresc_lucro_5a"] = ys.apply(inclinacao, axis=1)
    base["anos_com_lucro"] = (base[[f"_y{i}" for i in range(6)]] > 0).sum(axis=1)

    # ------------------------------------------------------------ conferências
    def flags(r):
        f = []
        if r.get("historico_outro_cnpj"):
            f.append("histórico de lucro completado com o CNPJ anterior ou o release documentado em correcoes.csv")
        if r.get("lucro_pela_dva"):
            f.append("lucro tirado da DVA porque a DRE veio zerada na CVM")
        if r.get("lucro_dre_dva_diverge"):
            f.append("lucro da DRE diverge mais de 10% da DVA")
        la, l12v = r.get("lucro_ano_fechado"), r.get("lucro_12m")
        if pd.notna(la) and pd.notna(l12v) and la > 0 and l12v > 0 and (l12v / la > 1.5 or l12v / la < 0.5):
            f.append("lucro de 12 meses muito diferente do ano fechado (possível efeito não recorrente)")
        if str(r.get("metodo_lucro", "")).startswith("anualizado"):
            f.append("lucro de 12 meses estimado: a CVM não trouxe o comparativo")
        if pd.isna(r["lucro_12m"]):
            f.append("sem lucro de 12 meses na CVM")
        if pd.isna(r["acoes"]) or r["acoes"] <= 0:
            f.append("sem número de ações")
        if pd.isna(r["pl"]):
            f.append("sem patrimônio")
        elif r["pl"] <= 0:
            f.append("patrimônio negativo")
        if r.get("setor_origem") == "setor da CVM":
            f.append("setor classificado pelo cadastro da CVM (revisar)")
        if pd.notna(r.get("div_liq_ebitda")) and r["div_liq_ebitda"] > 3:
            f.append("dívida líquida acima de 3x o EBITDA")
        if pd.notna(r["roe"]) and abs(r["roe"]) > 80:
            f.append("ROE fora do comum (conferir)")
        if pd.notna(r["dt_balanco"]):
            try:
                idade = (hoje - datetime.strptime(str(r["dt_balanco"])[:10], "%Y-%m-%d").date()).days
                if idade > 200:
                    f.append("balanço com mais de 6 meses")
            except ValueError:
                pass
        return "; ".join(f)

    base["conferir"] = base.apply(flags, axis=1)
    anterior = OUT / "fundamentos.csv"
    if anterior.exists():
        velho = pd.read_csv(anterior, dtype={"ticker": str})[["ticker", "lpa"]].drop_duplicates("ticker").rename(columns={"lpa": "lpa_ant"})
        base = base.merge(velho, on="ticker", how="left")
        mudou = (base["lpa_ant"].notna() & base["lpa"].notna() & (base["lpa_ant"] != 0)
                 & ((base["lpa"] / base["lpa_ant"] - 1).abs() > 0.5) & (base["dt_balanco"].notna()))
        base.loc[mudou, "conferir"] = base.loc[mudou, "conferir"].str.cat(["LPA mudou mais de 50% desde a última execução"] * mudou.sum(), sep="; ").str.strip("; ")
        base = base.drop(columns=["lpa_ant"])

    cols = ["ticker", "CD_CVM", "CNPJ_CIA", "DENOM_COMERC", "DENOM_SOCIAL", "SETOR_ATIV", "segmento", "dt_balanco",
            "lucro_12m", "metodo_lucro", "lucro_ano_fechado", "lucro_acum_ano", "lucro_acum_ano_ant", "pl", "pl_total", "acoes", "lpa", "vpa", "dpa_12m", "dpa_pago_12m", "fonte_dividendo", "roe", "receita_12m", "cresc_receita_5a", "cresc_lucro_5a", "lucro_medio_3a", "anos_com_lucro", "lucro_anos_estimados", "lucro_hist", "roe_medio_10a", "anos_roe_10a", "margem_media_10a", "hist_10a",
            "divida_bruta", "arrendamentos", "caixa", "divida_liquida", "ebitda_12m", "div_liq_pl", "div_liq_ebitda", "setor_chave", "setor", "recorrencia", "corte_setor", "gov", "setor_origem", "conferir"]
    for c in ("roe_medio_10a", "anos_roe_10a", "margem_media_10a", "hist_10a"):
        if c not in base.columns:
            base[c] = float("nan")
    base = base[cols].sort_values("ticker")
    for c in ("lucro_12m", "lucro_medio_3a", "metodo_lucro", "lucro_ano_fechado", "lucro_acum_ano", "lucro_acum_ano_ant", "pl", "pl_total", "acoes"):
        base[c] = base[c].round(0)
    for c in ("receita_12m", "divida_liquida", "divida_bruta", "arrendamentos", "caixa", "ebitda_12m"):
        base[c] = base[c].round(0)
    for c in ("lpa", "vpa", "dpa_12m", "dpa_pago_12m", "roe", "cresc_receita_5a", "cresc_lucro_5a", "div_liq_pl", "div_liq_ebitda", "roe_medio_10a", "margem_media_10a"):
        base[c] = base[c].round(4)
    base.to_csv(OUT / "fundamentos.csv", index=False)
    base[base["conferir"] != ""].to_csv(OUT / "conferir.csv", index=False)
    resumo = {
        "executado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dfp_ano": ano_dfp, "itr_ano": ano_itr if itr else None,
        "empresas_ativas": int(cad["CNPJ_CIA"].nunique()),
        "codigos": int(len(base)),
        "com_lucro_12m": int(base["lucro_12m"].notna().sum()),
        "a_conferir": int((base["conferir"] != "").sum()),
    }
    (OUT / "resumo.json").write_text(json.dumps(resumo, ensure_ascii=False, indent=2))
    print(json.dumps(resumo, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
