"""Página pública do monitor de lavoura. Para abrir: streamlit run streamlit_app.py

Aquisição, medição, interpretação e painel são os de monitor.py; aqui ficam só a tela,
a validação dos campos e o limite de uso.
"""
import importlib.util
import math
import os
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import streamlit as st

# A página é aberta e usa a chave do dono: estes limites seguram o custo.
ANALISES_POR_DIA = 3          # somando todos os visitantes
MAX_REGIAO = 80
LADO_KM = (2.0, 8.0)          # as cenas se sobrepõem em ~10 km; acima disso falta cobertura
MAX_DIAS_JANELA = 62
PRIMEIRA_DATA = date(2017, 1, 1)
BRASILIA = timezone(timedelta(hours=-3))
KM_POR_GRAU = 111.32
FONTES = ["Satélite (Sentinel-2)", "Simulado (teste com queda plantada em T6)"]


class CotaDiaria:
    """Conta as análises do dia. Fica em memória: zera se o servidor reiniciar."""

    def __init__(self):
        self.trava, self.dia, self.usadas = threading.Lock(), None, 0

    def _virar_dia(self):
        hoje = datetime.now(BRASILIA).date()
        if hoje != self.dia:
            self.dia, self.usadas = hoje, 0

    def restantes(self):
        with self.trava:
            self._virar_dia()
            return ANALISES_POR_DIA - self.usadas

    def reservar(self):
        """Gasta uma análise e devolve o dia dela; None se o dia já esgotou."""
        with self.trava:
            self._virar_dia()
            if self.usadas >= ANALISES_POR_DIA:
                return None
            self.usadas += 1
            return self.dia

    def devolver(self, dia):
        """Só para análise que parou antes de chamar a IA."""
        with self.trava:
            self._virar_dia()
            if dia == self.dia:
                self.usadas -= 1


@st.cache_resource
def cota_diaria():
    return CotaDiaria()           # uma só para todos os visitantes


@st.cache_resource
def uma_por_vez():
    return threading.Lock()       # o matplotlib não é seguro entre threads; poupa memória


def novo_monitor():
    """Cópia isolada de monitor.py: a configuração de um visitante não vaza para outro."""
    spec = importlib.util.spec_from_file_location(
        "monitor_execucao", Path(__file__).with_name("monitor.py"))
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def carregar_chave():
    """st.secrets primeiro; sem ele (uso local), o .env. Devolve se há chave."""
    try:
        os.environ["ANTHROPIC_API_KEY"] = st.secrets["ANTHROPIC_API_KEY"]
    except (KeyError, FileNotFoundError):
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).with_name(".env"))
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def carregar_exemplo():
    st.session_state.update(
        regiao="Fazenda Exemplo (fictícia), oeste da Bahia: soja, milho e algodão",
        lat=-12.315, lon=-45.90, lado=6.5, nuvem=20, fonte=FONTES[0],
        janela1=(date(2023, 12, 10), date(2023, 12, 31)),
        janela2=(date(2024, 2, 1), date(2024, 2, 29)))


def problema_nos_dados(regiao, lat, lon, janela1, janela2):
    """Devolve a mensagem do primeiro problema encontrado, ou None."""
    if not regiao:
        return "Descreva a lavoura e a região: a IA usa isso para levantar hipóteses."
    if lat is None or lon is None:
        return "Preencha a latitude e a longitude do centro da área."
    for nome, janela in (("primeiro", janela1), ("segundo", janela2)):
        if len(janela) != 2:
            return f"Escolha o início e o fim do {nome} período."
        if (janela[1] - janela[0]).days > MAX_DIAS_JANELA:
            return f"Use até {MAX_DIAS_JANELA} dias no {nome} período."
    if janela2[0] <= janela1[1]:
        return "O segundo período precisa começar depois do fim do primeiro."
    return None


def caixa(lat, lon, lado_km):
    dlat = lado_km / KM_POR_GRAU / 2
    dlon = dlat / math.cos(math.radians(lat))
    return tuple(round(v, 5) for v in (lon - dlon, lat - dlat, lon + dlon, lat + dlat))


def executar(m, simulado):
    """Roda o pipeline de monitor.py. Devolve o resultado, ou None se parou antes da IA."""
    try:
        m.confiar_no_repositorio_do_windows()
        n1, n2, c1, c2 = m.aquisicao_sintetica() if simulado else m.aquisicao_real()
        medidas = m.medir(n1, n2)
    except Exception as e:
        # Aqui não cai para o simulado: seriam números inventados sobre a área do visitante.
        print(f"Aquisição falhou: {type(e).__name__}: {e}")
        return None
    ia = {}
    try:
        ia = m.interpretar(medidas, c1, c2)
    except Exception as e:
        print(f"IA falhou: {type(e).__name__}: {e}")
    modo = "SINTÉTICO (escolhido na tela)" if simulado else "REAL (Sentinel-2)"
    with tempfile.TemporaryDirectory() as pasta:
        png = Path(pasta) / "painel.png"
        m.painel(n1, n2, medidas, ia, c1, c2, modo, png)
        imagem = png.read_bytes()
    regras = {x["talhao"]: m.status_pela_regra(x) for x in medidas}
    return {"imagem": imagem, "medidas": medidas, "ia": ia, "regras": regras, "modo": modo,
            "simulado": simulado, "plantado": m.TALHAO_PLANTADO, "cenas": (c1, c2)}


def analisar(regiao, lat, lon, lado, nuvem, janela1, janela2, simulado):
    st.session_state.pop("resultado", None)
    problema = problema_nos_dados(regiao, lat, lon, janela1, janela2)
    if problema:
        st.warning(problema)
        return
    if not carregar_chave():
        st.error("O app está sem a chave da IA configurada. Avise quem o publicou.")
        return
    dia = cota_diaria().reservar()
    if dia is None:
        st.warning(f"O limite de {ANALISES_POR_DIA} análises por dia foi atingido. Volte amanhã.")
        return
    m = novo_monitor()
    m.REGIAO, m.AOI, m.NUVEM_MAX = regiao, caixa(lat, lon, lado), nuvem
    m.JANELA_1, m.JANELA_2 = (tuple(d.isoformat() for d in j) for j in (janela1, janela2))
    with st.spinner("Buscando imagens, medindo o NDVI e interpretando. Leva cerca de um minuto..."):
        with uma_por_vez():
            resultado = executar(m, simulado)
    if resultado is None:
        cota_diaria().devolver(dia)
        st.error("Não encontrei imagens limpas dessa área nos dois períodos, ou o catálogo de "
                 "satélite não respondeu. Esta tentativa não contou no limite. Tente aumentar "
                 "a nuvem aceita, alongar os períodos ou diminuir a área.")
        return
    st.session_state["resultado"] = resultado


def mostrar_resultado(r):
    if r["simulado"]:
        st.warning("Dados SIMULADOS: nada aqui descreve a área informada.")
        if r["ia"]:
            criticos = [t for t, i in r["ia"].items() if i["status"] == "crítico"]
            passou = criticos == [r["plantado"]]
            st.write(f"Teste de resposta conhecida: queda plantada em {r['plantado']}; a IA marcou "
                     f"como crítico: {', '.join(criticos) or 'nenhum'}. "
                     f"**{'Passou' if passou else 'Falhou'}.**")
    if not r["ia"]:
        st.error("A medição funcionou, mas a IA não respondeu. O status abaixo é o da regra numérica.")
    st.image(r["imagem"], width="stretch")
    st.subheader("Tabela")
    linhas = []
    for x in r["medidas"]:
        i = r["ia"].get(x["talhao"], {})
        linhas.append({
            "Talhão": x["talhao"], "NDVI 1": x["ndvi_data1"], "NDVI 2": x["ndvi_data2"],
            "Variação": x["variacao"],
            "Área com queda > 0,2 (%)": x["pct_area_com_queda_maior_que_0.2"],
            "Status": i.get("status", r["regras"][x["talhao"]]),
            "Critério": i.get("criterio", ""),
            "Hipóteses a investigar": "; ".join(i.get("hipoteses", [])),
            "Ação": i.get("acao", "")})
    st.dataframe(pd.DataFrame(linhas), hide_index=True, width="stretch")
    divergentes = [t for t, i in r["ia"].items() if i["status"] != r["regras"][t]]
    if divergentes:
        st.warning("A IA divergiu da regra numérica em: " + ", ".join(
            f"{t} (a regra daria {r['regras'][t]})" for t in divergentes))


st.set_page_config(page_title="Monitor de lavoura por satélite", page_icon="🌱", layout="wide")
st.title("Monitor de lavoura por satélite")
st.write("Informe uma área e dois períodos. O código mede o vigor da vegetação (NDVI) em imagens "
         "do Sentinel-2 e a IA interpreta a mudança em cada talhão.")
st.button("Carregar exemplo", on_click=carregar_exemplo)

hoje = datetime.now(BRASILIA).date()
with st.form("dados"):
    regiao = st.text_input("Lavoura e região", key="regiao", max_chars=MAX_REGIAO,
                           placeholder="Ex.: soja de sequeiro em Sorriso-MT")
    a, b, c = st.columns(3)
    lat = a.number_input("Latitude do centro", -60.0, 75.0, None, 0.01, "%.5f", key="lat",
                         placeholder="Ex.: -12.31500")
    lon = b.number_input("Longitude do centro", -179.0, 179.0, None, 0.01, "%.5f", key="lon",
                         placeholder="Ex.: -45.90000")
    st.session_state.setdefault("lado", 6.0)
    lado = c.number_input("Lado da área (km)", *LADO_KM, step=0.5, format="%.1f", key="lado")
    a, b, c = st.columns(3)
    for chave in ("janela1", "janela2"):
        st.session_state.setdefault(chave, ())
    janela1 = a.date_input("Primeiro período", key="janela1", min_value=PRIMEIRA_DATA,
                           max_value=hoje, format="DD/MM/YYYY")
    janela2 = b.date_input("Segundo período", key="janela2", min_value=PRIMEIRA_DATA,
                           max_value=hoje, format="DD/MM/YYYY")
    st.session_state.setdefault("nuvem", 20)
    nuvem = c.slider("Nuvem aceita na cena (%)", 5, 60, step=5, key="nuvem")
    fonte = st.radio("Dados", FONTES, key="fonte", horizontal=True)
    enviar = st.form_submit_button("Analisar", type="primary")

if enviar:
    analisar(regiao.strip(), lat, lon, lado, nuvem, janela1, janela2, fonte == FONTES[1])
st.caption(f"Análises restantes hoje: {cota_diaria().restantes()} de {ANALISES_POR_DIA}, "
           "somando todos os visitantes.")
if "resultado" in st.session_state:
    mostrar_resultado(st.session_state["resultado"])

with st.expander("Como funciona"):
    st.markdown(f"""
**Método**
1. O código procura no catálogo público Earth Search a cena Sentinel-2 menos nublada de cada período. Se não achar, alarga o período uma vez, em 15 dias para cada lado.
2. Ele lê só a sua área, descarta nuvem e sombra e calcula o NDVI, que vai de −1 a 1: quanto maior, mais vegetação ativa.
3. A área é dividida em 9 talhões (T1 a T9, de noroeste a sudeste) e o código mede a média e a mudança de cada um.
4. O Claude Haiku recebe só esses números e a sua descrição, em uma única chamada, e devolve status, hipóteses e ação.

**Status**
- Crítico: variação de −0,20 ou pior, ou NDVI final abaixo de 0,30.
- Atenção: variação de −0,08 ou pior, ou NDVI final abaixo de 0,55.
- Saudável: os demais. O app avisa se a IA divergir dessa regra.

**Limites**
- Queda de NDVI pode ser colheita ou maturação normal. As causas são hipóteses para verificar em campo, não diagnóstico.
- Os talhões são uma grade regular, não os limites reais da fazenda, e a média pode esconder perda localizada.
- Cada pixel tem 10 m, e nuvem residual pode distorcer o resultado.
- São {ANALISES_POR_DIA} análises por dia, somando todos os visitantes. A contagem zera à meia-noite de Brasília ou se o app reiniciar.

**Dados**
- As imagens são públicas (Copernicus Sentinel-2). A fazenda do exemplo é fictícia; as imagens dela são reais. O modo simulado usa números inventados.
- As coordenadas vão para o catálogo de satélite, e a descrição vai para a API da Anthropic. Não escreva dados confidenciais.
""")
