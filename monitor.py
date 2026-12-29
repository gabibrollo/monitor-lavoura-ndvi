"""Monitoramento de lavoura por satélite (NDVI, Sentinel-2).

O código MEDE (NDVI por pixel e por talhão); a IA INTERPRETA os números.

  python monitor.py              dado real; cai para o sintético se a aquisição falhar
  python monitor.py --sintetico  força o teste de resposta conhecida
  python monitor.py --sem-ia     só medição e painel, sem chamar o Claude
"""
import argparse
import atexit
import io
import json
import math
import os
import ssl
import sys
import tempfile
import textwrap
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import numpy as np

# ───────────────────────── CONFIGURAÇÃO EDITÁVEL ─────────────────────────
REGIAO = "Luís Eduardo Magalhães-BA (oeste baiano: soja, milho, algodão; sequeiro e pivôs)"
AOI = (-45.93, -12.345, -45.87, -12.285)      # lon_min, lat_min, lon_max, lat_max
JANELA_1 = ("2023-12-10", "2023-12-31")
JANELA_2 = ("2024-02-01", "2024-02-29")
NUVEM_MAX = 20                                # % de nuvem na cena inteira
ALARGAR_DIAS = 15                             # alargamento único, para cada lado
GRADE = (3, 3)                                # linhas x colunas de talhões
MODELO = "claude-haiku-5-5"

# Critério de status: vai no prompt e também audita a resposta da IA.
CRITICO_QUEDA, CRITICO_NDVI = -0.20, 0.30
ATENCAO_QUEDA, ATENCAO_NDVI = -0.08, 0.55

TALHAO_PLANTADO = "T6"                        # anomalia conhecida do modo sintético
# ──────────────────────────────────────────────────────────────────────────

RAIZ = Path(__file__).resolve().parent
PNG = RAIZ / "evidencias" / "ndvi.png"
STAC_URL = "https://earth-search.aws.element84.com/v1"
COLECAO = "sentinel-2-l2a"
TALHOES = [f"T{i + 1}" for i in range(GRADE[0] * GRADE[1])]
SCL_INVALIDO = (0, 1, 3, 8, 9, 10)            # sem dado, defeito, sombra, nuvem, cirrus
MIN_VALIDO = 60                               # % mínimo de pixels limpos por talhão
LIMITES = [
    "Nuvem, sombra ou névoa residual pode distorcer o NDVI, mesmo com a máscara de nuvem.",
    "Pixel de 10 m enxerga o talhão, não a planta nem a linha de plantio.",
    "Talhões são uma grade regular didática, não os limites reais das fazendas.",
    "Causas são hipóteses a inspecionar em campo, não diagnóstico.",
]


# ───────────────────────── REDE (certificados) ─────────────────────────
def confiar_no_repositorio_do_windows():
    """Redes corporativas inspecionam TLS com CA própria, que o Windows conhece e o
    Python não. Soma essas CAs ao certifi; a verificação SSL continua LIGADA."""
    if sys.platform != "win32" or os.environ.get("REQUESTS_CA_BUNDLE"):
        return
    import certifi
    pems = [Path(certifi.where()).read_text(encoding="utf-8")]
    for repositorio in ("ROOT", "CA"):
        for cert, formato, uso in ssl.enum_certificates(repositorio):
            if formato == "x509_asn" and (uso is True or "1.3.6.1.5.5.7.3.1" in uso):
                pems.append(ssl.DER_cert_to_PEM_cert(cert))
    # Um arquivo por processo: execuções simultâneas não disputam a escrita.
    destino = Path(tempfile.gettempdir()) / f"ndvi-ca-{os.getpid()}.pem"
    atexit.register(destino.unlink, missing_ok=True)
    destino.write_text("\n".join(pems), encoding="utf-8")
    os.environ["REQUESTS_CA_BUNDLE"] = str(destino)


class ArquivoHttp(io.RawIOBase):
    """Arquivo remoto lido em blocos via HTTP Range: o GDAL pede só os trechos do COG
    que cobrem a AOI. Usa requests porque o curl do GDAL ignora a CA corporativa."""
    BLOCO = 1 << 17

    def __init__(self, url):
        import requests
        self.url, self.sessao = url, requests.Session()
        self.pos, self.cache, self.baixado = 0, {}, 0
        r = self.sessao.head(url, timeout=(10, 30))
        r.raise_for_status()
        self.tamanho = int(r.headers["Content-Length"])

    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.pos

    def seek(self, desloc, origem=0):
        self.pos = {0: 0, 1: self.pos, 2: self.tamanho}[origem] + desloc
        return self.pos

    def read(self, n=-1):
        fim = self.tamanho if n < 0 else min(self.pos + n, self.tamanho)
        if fim <= self.pos:
            return b""
        a, b = self.pos // self.BLOCO, (fim - 1) // self.BLOCO
        falta = [i for i in range(a, b + 1) if i not in self.cache]
        if falta:
            ini = falta[0] * self.BLOCO
            ult = min((falta[-1] + 1) * self.BLOCO, self.tamanho) - 1
            r = self.sessao.get(self.url, headers={"Range": f"bytes={ini}-{ult}"},
                                timeout=(10, 60))
            r.raise_for_status()
            if r.status_code != 206:
                raise OSError("servidor não aceitou leitura parcial")
            self.baixado += len(r.content)
            for k in range(falta[0], falta[-1] + 1):
                p = (k - falta[0]) * self.BLOCO
                self.cache[k] = r.content[p:p + self.BLOCO]
        dados = b"".join(self.cache[k] for k in range(a, b + 1))
        p = self.pos - a * self.BLOCO
        dados = dados[p:p + fim - self.pos]
        self.pos = fim
        return dados


# ───────────────────────── AQUISIÇÃO ─────────────────────────
def forma_grade():
    """Linhas e colunas da AOI com pixel de ~10 m."""
    lon0, lat0, lon1, lat1 = AOI
    m = 111_320
    return (round((lat1 - lat0) * m / 10),
            round((lon1 - lon0) * m * math.cos(math.radians((lat0 + lat1) / 2)) / 10))


def cobre_aoi(item):
    from matplotlib.path import Path as Poligono
    g = item.geometry
    partes = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
    x0, y0, x1, y1 = AOI
    cantos = [(x0, y0), (x0, y1), (x1, y0), (x1, y1)]
    return any(Poligono(np.array(p[0])[:, :2]).contains_points(cantos).all() for p in partes)


def buscar(catalogo, janela):
    itens = catalogo.search(collections=[COLECAO], bbox=AOI, datetime="/".join(janela),
                            query={"eo:cloud_cover": {"lt": NUVEM_MAX}}).items()
    return sorted((i for i in itens if cobre_aoi(i)),
                  key=lambda i: i.properties["eo:cloud_cover"])


def ler_janela(item, asset):
    """Lê só a AOI, já na grade comum (assim as duas datas ficam alinhadas)."""
    import rasterio
    from rasterio.transform import from_bounds
    from rasterio.vrt import WarpedVRT
    url = item.assets[asset].href
    remoto = ArquivoHttp(url)
    nome = "cog/" + url.split("://", 1)[1]

    def abridor(caminho, mode="rb", **_):
        if not str(caminho).replace("\\", "/").endswith(nome):
            raise FileNotFoundError(caminho)      # arquivos auxiliares que o GDAL procura
        return remoto

    lin, col = forma_grade()
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
        with rasterio.open(nome, opener=abridor) as src, \
                WarpedVRT(src, crs="EPSG:4326", width=col, height=lin,
                          transform=from_bounds(*AOI, col, lin)) as vrt:
            dados = vrt.read(1)
    return dados, remoto.baixado, remoto.tamanho


def calcular_ndvi(vermelho, nir):
    soma = nir + vermelho
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(soma > 0, (nir - vermelho) / soma, np.nan)


def ndvi_da_cena(item):
    with ThreadPoolExecutor(3) as ex:
        (red, b1, t1), (nir, b2, t2), (scl, b3, t3) = ex.map(
            lambda a: ler_janela(item, a), ("red", "nir", "scl"))    # B04, B08, máscara
    # Desde o baseline 04.00 a ESA soma 1000 aos valores. O Earth Search costuma já
    # desfazer isso (boa_offset_applied), embora o metadado da banda ainda diga -0.1.
    p = item.properties
    ajustar = (not p.get("earthsearch:boa_offset_applied", False)
               and float(p.get("s2:processing_baseline", "0")) >= 4)
    refl = [np.clip(b.astype(float) * 1e-4 - (0.1 if ajustar else 0), 0, None)
            for b in (red, nir)]
    invalido = (red == 0) | (nir == 0) | np.isin(scl, SCL_INVALIDO)
    return np.where(invalido, np.nan, calcular_ndvi(*refl)), b1 + b2 + b3, t1 + t2 + t3


def obter_data(catalogo, janela, rotulo):
    def alargada():
        a, b = map(date.fromisoformat, janela)
        d = timedelta(days=ALARGAR_DIAS)
        return (a - d).isoformat(), (b + d).isoformat()

    itens = buscar(catalogo, janela)
    if not itens:
        janela = alargada()
        print(f"  {rotulo}: nada na janela; alargando uma vez para {janela[0]} a {janela[1]}")
        itens = buscar(catalogo, janela)
    # A nuvem do catálogo é a da cena inteira; confere também a nuvem sobre a AOI.
    for item in itens[:3]:
        ndvi, baixado, total = ndvi_da_cena(item)
        limpo = min(100 * np.isfinite(b).mean() for b in blocos(ndvi).values())
        nuvem = item.properties["eo:cloud_cover"]
        print(f"  {rotulo}: {item.id} | nuvem na cena {nuvem:.1f}% | talhão menos limpo "
              f"{limpo:.0f}% válido | leu {baixado / 1e6:.1f} MB de {total / 1e6:.0f} MB")
        if limpo >= MIN_VALIDO:
            return ndvi, {"id": item.id, "data": item.datetime.date().isoformat(),
                          "nuvem": nuvem}
    raise RuntimeError(f"{rotulo}: nenhuma cena utilizável para a AOI")


def aquisicao_real():
    from pystac_client import Client
    catalogo = Client.open(STAC_URL, timeout=30)
    n1, c1 = obter_data(catalogo, JANELA_1, "Data 1")
    n2, c2 = obter_data(catalogo, JANELA_2, "Data 2")
    return n1, n2, c1, c2


def aquisicao_sintetica():
    """Dois NDVI artificiais: todos os talhões ganham vigor, menos o plantado."""
    rng = np.random.default_rng(42)
    forma = forma_grade()
    n1, n2 = np.empty(forma), np.empty(forma)
    b1, b2 = blocos(n1), blocos(n2)               # visões: escrever nelas altera n1 e n2
    for t in TALHOES:
        base = rng.uniform(0.55, 0.65)
        b1[t][:] = base
        b2[t][:] = 0.28 if t == TALHAO_PLANTADO else base + rng.uniform(0.14, 0.22)
        for b in (b1[t], b2[t]):
            b[:3], b[-3:], b[:, :3], b[:, -3:] = 0.18, 0.18, 0.18, 0.18     # carreadores
    ruido = lambda: rng.normal(0, 0.03, forma)
    return (np.clip(n1 + ruido(), -1, 1), np.clip(n2 + ruido(), -1, 1),
            {"id": "sintético", "data": JANELA_1[0], "nuvem": 0.0},
            {"id": "sintético", "data": JANELA_2[0], "nuvem": 0.0})


# ───────────────────────── MEDIÇÃO (só código) ─────────────────────────
def blocos(raster):
    """Recorta em talhões T1..Tn, de noroeste para sudeste."""
    partes = [b for faixa in np.array_split(raster, GRADE[0], axis=0)
              for b in np.array_split(faixa, GRADE[1], axis=1)]
    return dict(zip(TALHOES, partes))


def medir(n1, n2):
    # Só compara pixels limpos nas DUAS datas; senão a diferença mistura áreas distintas.
    ambos = np.isfinite(n1) & np.isfinite(n2)
    b1, b2 = blocos(np.where(ambos, n1, np.nan)), blocos(np.where(ambos, n2, np.nan))
    linhas = []
    for t in TALHOES:
        valido = np.isfinite(b1[t])
        if not valido.any():
            raise RuntimeError(f"{t}: sem pixels limpos em comum nas duas datas")
        m1, m2 = np.nanmean(b1[t]), np.nanmean(b2[t])
        linhas.append({
            "talhao": t, "ndvi_data1": round(float(m1), 3), "ndvi_data2": round(float(m2), 3),
            "variacao": round(float(m2 - m1), 3),
            "desvio_padrao_data2": round(float(np.nanstd(b2[t])), 3),
            "pct_area_com_queda_maior_que_0.2":
                round(100 * float(((b2[t] - b1[t]) < -0.2).sum() / valido.sum()), 1),
            "pct_pixels_validos": round(100 * float(valido.mean()), 1)})
    return linhas


def status_pela_regra(m):
    if m["variacao"] <= CRITICO_QUEDA or m["ndvi_data2"] < CRITICO_NDVI:
        return "crítico"
    if m["variacao"] <= ATENCAO_QUEDA or m["ndvi_data2"] < ATENCAO_NDVI:
        return "atenção"
    return "saudável"


# ───────────────────────── INTERPRETAÇÃO (IA, 1 chamada) ─────────────────────────
FERRAMENTA = {
    "name": "registrar_interpretacao",
    "description": "Registra a interpretação agronômica de TODOS os talhões, um item por talhão.",
    "strict": True,
    "input_schema": {
        "type": "object", "additionalProperties": False, "required": ["talhoes"],
        "properties": {"talhoes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["talhao", "criterio", "status", "hipoteses", "acao"],
            "properties": {
                "talhao": {"type": "string", "enum": TALHOES},
                "criterio": {"type": "string",
                             "description": "Confira os números contra as regras e conclua."},
                # Depois do critério, de propósito: o modelo escreve em ordem, e com o status
                # antes ele cravava o veredito sem conferir os números.
                "status": {"type": "string", "enum": ["saudável", "atenção", "crítico"],
                           "description": "O mesmo status concluído em criterio."},
                "hipoteses": {"type": "array", "items": {"type": "string"},
                              "description": "1 a 3 causas possíveis A INVESTIGAR, como hipótese."},
                "acao": {"type": "string",
                         "description": "Ação recomendada, até 90 caracteres."}}}}}}}

SISTEMA = f"""Você é agrônomo de monitoramento remoto. Recebe estatísticas de NDVI já medidas \
por código a partir de satélite. Não calcule, corrija nem invente valores: apenas leia os números \
fornecidos. Responda em português do Brasil, para todos os talhões, exatamente uma vez cada.

Critério de status (aplique nesta ordem):
- crítico: variação <= {CRITICO_QUEDA} ou NDVI da data 2 < {CRITICO_NDVI}
- atenção: variação <= {ATENCAO_QUEDA} ou NDVI da data 2 < {ATENCAO_NDVI}
- saudável: os demais

O status mede perda ou falta de vigor, não prejuízo. Queda forte pode ser maturação ou colheita \
normal, sobretudo em pivô, além de estresse hídrico, falha de plantio, praga ou doença. O NDVI \
não distingue essas causas: apresente-as como hipóteses a investigar, nunca como diagnóstico. \
Um talhão da grade pode misturar lavouras diferentes; desvio padrão alto e queda em só parte da \
área são sinais disso. Dê uma ação concreta e verificável em campo."""


def interpretar(medidas, c1, c2):
    import anthropic
    import certifi
    from dotenv import load_dotenv
    load_dotenv(RAIZ / ".env")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY vazia; preencha o arquivo .env")
    contexto = ssl.create_default_context(cafile=os.environ.get("REQUESTS_CA_BUNDLE")
                                          or certifi.where())
    # max_retries=0: garante uma única chamada por execução.
    cliente = anthropic.Anthropic(
        max_retries=0, timeout=120, http_client=anthropic.DefaultHttpxClient(verify=contexto))
    dados = {"regiao": REGIAO, "data1": c1["data"], "data2": c2["data"], "talhoes": medidas}
    r = cliente.messages.create(
        model=MODELO, max_tokens=16000, system=SISTEMA, tools=[FERRAMENTA],
        tool_choice={"type": "tool", "name": FERRAMENTA["name"]},
        messages=[{"role": "user", "content": json.dumps(dados, ensure_ascii=False)}])
    if r.stop_reason != "tool_use":
        raise RuntimeError(f"resposta incompleta da IA (stop_reason={r.stop_reason})")
    itens = next(b for b in r.content if b.type == "tool_use").input["talhoes"]
    if sorted(i["talhao"] for i in itens) != sorted(TALHOES):
        raise RuntimeError("a IA não devolveu cada talhão exatamente uma vez")
    print(f"  {MODELO}: 1 chamada, {r.usage.input_tokens} tokens de entrada e "
          f"{r.usage.output_tokens} de saída")
    return {i["talhao"]: i for i in itens}


# ───────────────────────── EVIDÊNCIA ─────────────────────────
def num(v, sinal=False):
    return f"{v:{'+' if sinal else ''}.2f}".replace(".", ",").replace("-", "−")


def painel(n1, n2, medidas, ia, c1, c2, modo, destino):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.patheffects as pe
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap

    tinta, suave = "#191919", "#666666"
    cor_status = {"saudável": ("#0aac23", "o"), "atenção": ("#fbb315", "^"),
                  "crítico": ("#dc3c3d", "X")}
    verdes = plt.get_cmap("Greens").copy()
    dif = LinearSegmentedColormap.from_list("dif", ["#a81f20", "#ec4647", "#efefef",
                                                    "#338ced", "#0e3d7e"])
    for mapa in (verdes, dif):
        mapa.set_bad("#b8b8b8")
    plt.rcParams.update({"font.family": ["Segoe UI", "DejaVu Sans"], "text.color": tinta,
                         "text.parse_math": False})      # "$" no texto é literal
    fig = plt.figure(figsize=(16, 13.5), facecolor="white")
    gs = fig.add_gridspec(2, 3, height_ratios=[1, 1.25], left=.03, right=.97, top=.885,
                          bottom=.085, hspace=.1, wspace=.08)
    fig.text(.03, .965, "Monitor de lavoura por satélite: NDVI por talhão", fontsize=20,
             weight="bold", va="center")
    fig.text(.03, .935, f"MODO: {modo}", fontsize=13, weight="bold", va="center",
             color=tinta if modo.startswith("REAL") else "#dc3c3d")
    origem = (f"Sentinel-2 L2A, {c1['id']} e {c2['id']}" if modo.startswith("REAL")
              else f"Rasters simulados, com queda plantada em {TALHAO_PLANTADO}")
    fig.text(.03, .912, f"{REGIAO}   |   {origem}", fontsize=10, color=suave, va="center")

    lin, col = n1.shape
    ys = np.cumsum([0] + [len(p) for p in np.array_split(np.arange(lin), GRADE[0])])
    xs = np.cumsum([0] + [len(p) for p in np.array_split(np.arange(col), GRADE[1])])
    for k, (img, titulo, cmap, vmin, vmax) in enumerate([
            (n1, f"NDVI em {date.fromisoformat(c1['data']):%d/%m/%Y}", verdes, 0, .95),
            (n2, f"NDVI em {date.fromisoformat(c2['data']):%d/%m/%Y}", verdes, 0, .95),
            (n2 - n1, "Diferença (data 2 − data 1): vermelho = queda", dif, -.8, .8)]):
        ax = fig.add_subplot(gs[0, k])
        im = ax.imshow(img, cmap=cmap, vmin=vmin, vmax=vmax, interpolation="nearest")
        ax.vlines(xs[1:-1] - .5, -.5, lin - .5, color=tinta, lw=1.2)
        ax.hlines(ys[1:-1] - .5, -.5, col - .5, color=tinta, lw=1.2)
        for i, t in enumerate(TALHOES):
            a, b = divmod(i, GRADE[1])
            ax.text(xs[b] + .03 * col, ys[a] + .03 * lin, t, va="top", fontsize=12,
                    weight="bold", path_effects=[pe.withStroke(linewidth=3, foreground="white")])
        ax.set_xticks([]), ax.set_yticks([])
        ax.set_title(titulo, fontsize=12, loc="left")
        barra = fig.colorbar(im, ax=ax, orientation="horizontal", fraction=.045, pad=.03)
        barra.outline.set_visible(False)
        barra.ax.tick_params(labelsize=9, colors=suave)

    ax = fig.add_subplot(gs[1, :])
    ax.set(xlim=(0, 1), ylim=(len(medidas) + 1, 0))
    ax.axis("off")
    x = [.005, .085, .165, .245, .35, .455]
    nomes = ["Talhão", "NDVI data 1", "NDVI data 2", "Variação", "Status (IA)",
             "Ação recomendada (IA)"]
    for xi, nome in zip(x, nomes):
        ax.text(xi, .6, nome, fontsize=11, weight="bold", color=suave, va="center")
    for i, m in enumerate(medidas, 1):
        y = i + .5
        ax.axhline(i, color="#dddddd", lw=.8)
        for xi, txt in zip(x, [m["talhao"], num(m["ndvi_data1"]), num(m["ndvi_data2"]),
                               num(m["variacao"], True)]):
            ax.text(xi, y, txt, fontsize=12, va="center")
        r = ia.get(m["talhao"])
        if r:
            cor, marca = cor_status[r["status"]]
            ax.scatter(x[4] + .006, y, color=cor, marker=marca, s=90)
            ax.text(x[4] + .018, y, r["status"], fontsize=12, va="center")
            acao = textwrap.shorten(r["acao"], 190, placeholder="…")
            ax.text(x[5], y, textwrap.fill(acao, 98), fontsize=10.5, va="center",
                    linespacing=1.15)
        else:
            ax.text(x[4], y, "sem interpretação", fontsize=10.5, va="center", color=suave)
            ax.text(x[5], y, "IA não executada nesta rodada", fontsize=10.5, va="center",
                    color=suave)
    fig.text(.03, .043, "Limites:  " + "  ".join(LIMITES[:2]) + "\n" + "  ".join(LIMITES[2:])
             + "  Cinza = pixel mascarado (nuvem ou sombra).", fontsize=9.5, color=suave,
             va="center", linespacing=1.5)
    destino.parent.mkdir(exist_ok=True)
    fig.savefig(destino, dpi=130)
    plt.close(fig)


# ───────────────────────── ORQUESTRAÇÃO ─────────────────────────
def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Monitor de lavoura por NDVI")
    ap.add_argument("--sintetico", action="store_true", help="força o teste de resposta conhecida")
    ap.add_argument("--sem-ia", action="store_true", help="não chama o Claude")
    args = ap.parse_args()
    confiar_no_repositorio_do_windows()

    print("[1/4] Aquisição")
    modo = "REAL (Sentinel-2)"
    if args.sintetico:
        modo = "SINTÉTICO (forçado por --sintetico)"
        n1, n2, c1, c2 = aquisicao_sintetica()
        medidas = medir(n1, n2)
    else:
        try:
            n1, n2, c1, c2 = aquisicao_real()
            medidas = medir(n1, n2)
        except Exception as e:      # rede, catálogo ou cena inutilizável: segue no sintético
            print(f"  FALHOU ({type(e).__name__}): {str(e)[:300]}")
            modo = "SINTÉTICO (a aquisição real falhou)"
            n1, n2, c1, c2 = aquisicao_sintetica()
            medidas = medir(n1, n2)
    print(f"  MODO: {modo}")

    print("\n[2/4] Medição (código)\n  Talhão  NDVI 1  NDVI 2  Variação  Válidos")
    for m in medidas:
        print(f"  {m['talhao']:<6}  {num(m['ndvi_data1']):>6}  {num(m['ndvi_data2']):>6}  "
              f"{num(m['variacao'], True):>8}  {m['pct_pixels_validos']:>6.0f}%")

    print("\n[3/4] Interpretação (IA)")
    ia, erro = {}, "desligada por --sem-ia" if args.sem_ia else None
    if not args.sem_ia:
        try:
            ia = interpretar(medidas, c1, c2)
        except Exception as e:
            erro = f"{type(e).__name__}: {str(e)[:300]}"
    if erro:
        print(f"  NÃO EXECUTADA: {erro}")
    for m in medidas if ia else []:
        r, regra = ia[m["talhao"]], status_pela_regra(m)
        print(f"  {m['talhao']} {r['status'].upper()}: {r['criterio']}")
        print(f"     hipóteses a investigar: {'; '.join(r['hipoteses'])}")
        print(f"     ação: {r['acao']}")
        if r["status"] != regra:
            print(f"     AVISO: a IA divergiu do critério numérico, que daria '{regra}'")

    print("\n[4/4] Evidência")
    # O teste forçado tem PNG próprio, para não sobrescrever o resultado real.
    destino = PNG.with_name("ndvi_sintetico.png") if args.sintetico else PNG
    painel(n1, n2, medidas, ia, c1, c2, modo, destino)
    print(f"  PNG: {destino}")

    if modo.startswith("SINTÉTICO"):
        pior = min(medidas, key=lambda m: m["variacao"])["talhao"]
        ok_codigo = pior == TALHAO_PLANTADO
        print(f"\nTESTE DE RESPOSTA CONHECIDA (queda plantada em {TALHAO_PLANTADO})")
        print(f"  Medição: maior queda em {pior} -> {'PASSOU' if ok_codigo else 'FALHOU'}")
        if ia:
            criticos = [t for t in TALHOES if ia[t]["status"] == "crítico"]
            ok_ia = criticos == [TALHAO_PLANTADO]
            print(f"  IA: críticos = {criticos or 'nenhum'} -> {'PASSOU' if ok_ia else 'FALHOU'}")
        else:
            print("  IA: NÃO TESTADA (interpretação não executada)")

    print(f"\nMODO: {modo}\nLIMITES")
    for limite in LIMITES:
        print(f"  - {limite}")
    return 0 if ia or args.sem_ia else 1


if __name__ == "__main__":
    sys.exit(main())
