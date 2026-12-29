# monitor-lavoura-ndvi

Compara o vigor da vegetação (NDVI) de uma lavoura em dois períodos, com imagens públicas do satélite Sentinel-2 (10 m). O código mede cada talhão; o Claude Haiku interpreta os números em uma única chamada.

## Testar com os seus dados

No app, clique em **Carregar exemplo** para ver um caso pronto, ou preencha:

| Campo | O que informar |
|---|---|
| Lavoura e região | Descrição curta, usada pela IA nas hipóteses |
| Latitude e longitude | Centro da área, em graus decimais (sul e oeste são negativos) |
| Lado da área | De 2 a 8 km; a área é dividida em 9 talhões |
| Dois períodos | Até 62 dias cada, o segundo depois do primeiro |
| Nuvem aceita | Aumente se nenhuma imagem for encontrada |
| Dados | Satélite, ou simulado (teste com queda plantada no talhão T6) |

O resultado traz os mapas, a tabela por talhão, as hipóteses e a ação sugerida. O app aceita **3 análises por dia, somando todos os visitantes**. A contagem fica em memória e zera se o app reiniciar.

## Rodar localmente (PowerShell)

```powershell
python -m venv C:\venvs\ndvi
C:\venvs\ndvi\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env   # depois preencha ANTHROPIC_API_KEY
C:\venvs\ndvi\Scripts\python.exe -m streamlit run streamlit_app.py
```

Também dá para rodar pela linha de comando, com a área e as datas do topo de `monitor.py`:

| Comando | Efeito |
|---|---|
| `python monitor.py` | Dado real; usa o simulado se a aquisição falhar |
| `python monitor.py --sintetico` | Teste de resposta conhecida |
| `python monitor.py --sem-ia` | Só medição e painel, sem custo |

## Publicar no Streamlit Community Cloud

Aponte o app para `streamlit_app.py` e, em *Advanced settings > Secrets*, cole:

```toml
ANTHROPIC_API_KEY = "sua-chave"
```

A chave nunca entra no repositório: `.env` e `.streamlit/secrets.toml` estão no `.gitignore`.

## Limites

- Queda de NDVI pode ser colheita ou maturação normal. As causas são hipóteses a verificar em campo, não diagnóstico.
- Os talhões são uma grade regular, não os limites reais da fazenda, e a média pode esconder perda localizada.
- Nuvem residual pode distorcer o NDVI, mesmo com a máscara.

## Dados

As imagens são públicas (Copernicus Sentinel-2, via Earth Search). A fazenda do exemplo é fictícia; as imagens dela são reais. O modo simulado usa números inventados. As coordenadas vão para o catálogo de satélite, e a descrição vai para a API da Anthropic: não informe dados confidenciais.
