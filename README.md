# b3-dados-cvm

Fundamentos de todas as companhias abertas listadas na B3, calculados todo dia útil a partir dos **dados abertos oficiais da CVM** (cadastro, formulário cadastral, DFP e ITR).

## O que sai

- `data/fundamentos.csv`: uma linha por código de negociação, com lucro dos últimos 12 meses da controladora, patrimônio líquido da controladora, ações em circulação, LPA, VPA, dividendos por ação em 12 meses, ROE e a data do último balanço.
- `data/conferir.csv`: as empresas com algum sinal de dado estranho, como patrimônio negativo, ROE fora do comum, balanço antigo ou LPA que mudou mais de 50% de um dia para o outro. Elas continuam no arquivo principal, marcadas na coluna `conferir`.
- `data/resumo.json`: data da execução e contagens.

## Como roda

O GitHub Actions roda `scripts/cvm_fundamentos.py` de segunda a sexta, às 19h17 (horário de Recife), e grava o resultado aqui. Cada dia fica no histórico do repositório. Para rodar na hora: aba **Actions** › **Fundamentos CVM** › **Run workflow**.

## Como é calculado

- **Lucro de 12 meses** = lucro do último exercício fechado (DFP) + lucro acumulado no ano pelo último ITR − mesmo período do ano anterior. Usa a linha atribuída aos sócios da controladora quando existe.
- **Patrimônio** = patrimônio líquido consolidado menos a participação de não controladores, do balanço mais recente.
- **Ações** = total do capital integralizado menos ações em tesouraria, da composição do capital mais recente.
- **Dividendos** = dividendos e JCP pagos (fluxo de caixa de financiamento) em 12 meses, pela mesma regra do lucro.
- Valores em reais (a escala "MIL" da CVM é convertida). Sempre a última versão (reapresentação) de cada documento.

Fonte: [Portal de Dados Abertos da CVM](https://dados.cvm.gov.br/).
