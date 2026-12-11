"""
Robô de alertas de apostas - versão nuvem (GitHub Actions + app ntfy)
Cada execução: analisa os jogos do dia (1x por dia) e confere os jogos ao vivo.
Não precisa instalar nada: usa só bibliotecas que já vêm com o Python.
"""
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# ======================= CONFIGURAÇÃO =======================
API_KEY = os.environ.get("APIFOOTBALL_KEY", "")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
LIMITE_DIARIO = 95         # plano grátis da API-Football = 100 consultas/dia
HORA_PRE_JOGO = 7          # análise do dia a partir das 07:00
BOOKMAKER = 8              # 8 = Bet365 (odds de referência)

REGRAS = {
    "fav_prob_min": 0.65,        # favorito com >= 65% pré-jogo
    "fav_minuto": 55,            # alerta se não estiver ganhando a partir dos 55'
    "gols_prob_min": 0.60,       # jogo com >= 60% de mais de 2,5 gols
    "gols_minuto_1t": 40,        # 0 x 0 a partir dos 40'
    "gols_minuto_2t": 65,        # no máximo 1 gol a partir dos 65'
    "esc_esperado_min": 9.5,     # só vigia escanteios com linha >= 9,5
    "esc_minuto": 55,
    "esc_ritmo": 0.6,            # alerta se escanteios < 60% do ritmo esperado
    "max_alvos": 20,             # jogos vigiados por dia
    "paginas_odds": 10,          # cada página = 10 jogos analisados
    "intervalo_min_seg": 540,    # o GitHub roda a cada 10 min
}
# ============================================================

TZ = ZoneInfo("America/Sao_Paulo")
BASE = "https://v3.football.api-sports.io"
ARQ = Path(__file__).parent / "dados.json"
FIM = {"FT", "AET", "PEN", "CANC", "PST", "ABD", "AWD", "WO"}


class LimiteAtingido(Exception):
    pass


def agora():
    return datetime.now(TZ)


def carregar():
    if ARQ.exists():
        return json.loads(ARQ.read_text(encoding="utf-8"))
    return {"dia_req": "", "req": 0, "dia_alvos": "", "ultima": "",
            "alvos": {}, "alertas": [], "disparados": []}


estado = carregar()


def salvar():
    ARQ.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")


# ----------------------------- API -----------------------------
def api(caminho, **params):
    hoje = agora().date().isoformat()
    if estado["dia_req"] != hoje:
        estado["dia_req"], estado["req"] = hoje, 0
    if estado["req"] >= LIMITE_DIARIO:
        raise LimiteAtingido()
    url = f"{BASE}/{caminho}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"x-apisports-key": API_KEY})
    estado["req"] += 1
    with urllib.request.urlopen(req, timeout=30) as r:
        dados = json.loads(r.read().decode())
    if dados.get("errors"):
        raise RuntimeError(f"API-Football: {dados['errors']}")
    return dados


# --------------------------- notificação ---------------------------
def notificar(titulo, mensagem, prioridade=4):
    if not NTFY_TOPIC:
        print("[sem NTFY_TOPIC]", titulo, "|", mensagem)
        return
    corpo = json.dumps({"topic": NTFY_TOPIC, "title": titulo,
                        "message": mensagem, "priority": prioridade}).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=corpo,
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()


# ------------------------- probabilidades -------------------------
def prob_1x2(valores):
    inv = {v["value"]: 1 / float(v["odd"]) for v in valores if float(v["odd"]) > 1}
    s = sum(inv.values()) or 1
    return {k: x / s for k, x in inv.items()}


def prob_mais_menos(valores):
    linhas = {}
    for v in valores:
        tipo, _, linha = str(v["value"]).partition(" ")
        try:
            linhas.setdefault(float(linha), {})[tipo] = float(v["odd"])
        except ValueError:
            continue
    out = {}
    for linha, d in linhas.items():
        if d.get("Over", 0) > 1 and d.get("Under", 0) > 1:
            io, iu = 1 / d["Over"], 1 / d["Under"]
            out[linha] = io / (io + iu)
    return out


def analisar(jogo, apostas):
    casa, fora = jogo["teams"]["home"]["name"], jogo["teams"]["away"]["name"]
    a = {"id": jogo["fixture"]["id"], "inicio": jogo["fixture"]["date"],
         "liga": f'{jogo["league"]["country"]} - {jogo["league"]["name"]}',
         "casa": casa, "fora": fora, "sinais": {}, "fim": False}
    s = a["sinais"]
    for b in apostas:
        nome = b.get("name", "")
        if nome == "Match Winner":
            p = prob_1x2(b["values"])
            pc, pf = p.get("Home", 0), p.get("Away", 0)
            if max(pc, pf) >= REGRAS["fav_prob_min"]:
                lado = "home" if pc >= pf else "away"
                s["favorito"] = {"lado": lado, "time": casa if lado == "home" else fora,
                                 "prob": round(max(pc, pf), 3)}
        elif nome == "Goals Over/Under":
            l = prob_mais_menos(b["values"])
            if l.get(2.5, 0) >= REGRAS["gols_prob_min"]:
                s["gols"] = {"over25": round(l[2.5], 3)}
        elif "corner" in nome.lower() and "over" in nome.lower():
            l = prob_mais_menos(b["values"])
            if l:
                linha = min(l, key=lambda x: abs(l[x] - 0.5))
                if linha >= REGRAS["esc_esperado_min"]:
                    s["escanteios"] = {"esperado": linha}
    if not s:
        return None
    a["forca"] = max([s.get("favorito", {}).get("prob", 0),
                      s.get("gols", {}).get("over25", 0),
                      0.6 if "escanteios" in s else 0])
    return a


# --------------------------- pré-jogo ---------------------------
def pre_jogo():
    hoje = agora().date().isoformat()
    fx = api("fixtures", date=hoje, timezone="America/Sao_Paulo")
    jogos = {f["fixture"]["id"]: f for f in fx["response"]
             if f["fixture"]["status"]["short"] == "NS"}
    candidatos, pagina = [], 1
    while pagina <= REGRAS["paginas_odds"]:
        od = api("odds", date=hoje, bookmaker=BOOKMAKER, page=pagina,
                 timezone="America/Sao_Paulo")
        for item in od["response"]:
            jogo = jogos.get(item["fixture"]["id"])
            if jogo and item.get("bookmakers"):
                a = analisar(jogo, item["bookmakers"][0]["bets"])
                if a:
                    candidatos.append(a)
        if pagina >= od.get("paging", {}).get("total", 1):
            break
        pagina += 1
    candidatos.sort(key=lambda x: x["forca"], reverse=True)
    estado["alvos"] = {str(a["id"]): a for a in candidatos[:REGRAS["max_alvos"]]}
    estado["dia_alvos"], estado["disparados"] = hoje, []

    linhas = []
    for a in sorted(estado["alvos"].values(), key=lambda x: x["inicio"]):
        s, t = a["sinais"], []
        if "favorito" in s:
            t.append(f'fav {s["favorito"]["time"]} {s["favorito"]["prob"]:.0%}')
        if "gols" in s:
            t.append(f'+2,5 {s["gols"]["over25"]:.0%}')
        if "escanteios" in s:
            t.append(f'esc {s["escanteios"]["esperado"]}')
        h = datetime.fromisoformat(a["inicio"]).strftime("%H:%M")
        linhas.append(f'{h} {a["casa"]} x {a["fora"]} · {", ".join(t)}')
    notificar(f"📋 {len(linhas)} jogos vigiados hoje",
              "\n".join(linhas) or "Nenhum jogo passou nos critérios.", prioridade=2)


# ---------------------------- ao vivo ----------------------------
def extrair_stats(f):
    ids = {f["teams"]["home"]["id"]: "home", f["teams"]["away"]["id"]: "away"}
    out = {"home": {}, "away": {}}
    for bloco in f.get("statistics") or []:
        lado = ids.get(bloco["team"]["id"])
        if lado:
            for st in bloco["statistics"]:
                v = st["value"]
                if isinstance(v, str) and v.endswith("%"):
                    v = int(v[:-1])
                out[lado][st["type"]] = v or 0
    return out


def disparar(alvo, chave, titulo, corpo):
    marca = f'{alvo["id"]}:{chave}'
    if marca in estado["disparados"]:
        return
    estado["disparados"].append(marca)
    estado["alertas"].insert(0, {"hora": agora().strftime("%d/%m %H:%M"),
                                 "titulo": titulo, "corpo": corpo})
    del estado["alertas"][100:]
    notificar(titulo, corpo)


def avaliar(alvo, f):
    st = f["fixture"]["status"]
    codigo, minuto = st["short"], st["elapsed"] or 0
    gc, gf = f["goals"]["home"] or 0, f["goals"]["away"] or 0
    if codigo in FIM:
        alvo["fim"], alvo["final"] = True, f"{gc} x {gf}"
        return
    if codigo in ("NS", "TBD"):
        return
    stats = extrair_stats(f)
    jogo = f'{alvo["casa"]} {gc} x {gf} {alvo["fora"]} ({minuto}\')'
    s = alvo["sinais"]

    fav = s.get("favorito")
    if fav and minuto >= REGRAS["fav_minuto"]:
        outro = "away" if fav["lado"] == "home" else "home"
        g_fav, g_out = (gc, gf) if fav["lado"] == "home" else (gf, gc)
        if g_fav <= g_out:
            cf = stats[fav["lado"]].get("Total Shots") or 0
            co = stats[outro].get("Total Shots") or 0
            dom = " Domina e não converte." if cf >= 2 * max(co, 1) else ""
            disparar(alvo, "fav", f'⚠️ {fav["time"]} ({fav["prob"]:.0%} pré) não está ganhando',
                     f"{jogo}. Chutes {cf} x {co}.{dom}")

    g = s.get("gols")
    if g:
        total = gc + gf
        if REGRAS["gols_minuto_1t"] <= minuto < REGRAS["gols_minuto_2t"] and total == 0:
            disparar(alvo, "gols1", f'⚽ Gols atrasados ({g["over25"]:.0%} de +2,5 pré)',
                     f"{jogo}. Ainda 0 x 0.")
        if minuto >= REGRAS["gols_minuto_2t"] and total <= 1:
            disparar(alvo, "gols2", f'⚽ Só {total} gol(s) ({g["over25"]:.0%} de +2,5 pré)', f"{jogo}.")

    e = s.get("escanteios")
    if e and minuto >= REGRAS["esc_minuto"]:
        esc = (stats["home"].get("Corner Kicks") or 0) + (stats["away"].get("Corner Kicks") or 0)
        ritmo = e["esperado"] * min(minuto, 90) / 90
        if esc < ritmo * REGRAS["esc_ritmo"]:
            disparar(alvo, "esc", f'🚩 Escanteios abaixo do ritmo (linha {e["esperado"]})',
                     f"{jogo}. {esc} escanteios; o esperado até agora era ~{ritmo:.0f}.")

    vermelhos = (stats["home"].get("Red Cards") or 0) + (stats["away"].get("Red Cards") or 0)
    if vermelhos > alvo.get("vermelhos", 0):
        alvo["vermelhos"] = vermelhos
        disparar(alvo, f"red{vermelhos}", "🟥 Cartão vermelho",
                 f"{jogo}. Reveja suas apostas nesse jogo.")


def alvos_ativos():
    h = agora()
    return [a for a in estado["alvos"].values()
            if not a["fim"] and datetime.fromisoformat(a["inicio"]) - timedelta(minutes=5)
            <= h <= datetime.fromisoformat(a["inicio"]) + timedelta(minutes=130)]


def hora_de_consultar(ativos):
    """Espaça as consultas para as que sobraram durarem até o último jogo."""
    if not estado["ultima"]:
        return True
    fim = max(datetime.fromisoformat(a["inicio"]) for a in estado["alvos"].values()
              if not a["fim"]) + timedelta(minutes=130)
    seg_restantes = max((fim - agora()).total_seconds(), 60)
    lotes = (len(ativos) + 19) // 20
    sobra = max(LIMITE_DIARIO - estado["req"], 1)
    intervalo = max(REGRAS["intervalo_min_seg"], seg_restantes * lotes / sobra)
    passou = (agora() - datetime.fromisoformat(estado["ultima"])).total_seconds()
    return passou >= intervalo


def ao_vivo():
    ativos = alvos_ativos()
    if not ativos or not hora_de_consultar(ativos):
        return 0
    for i in range(0, len(ativos), 20):
        lote = ativos[i:i + 20]
        r = api("fixtures", ids="-".join(str(a["id"]) for a in lote),
                timezone="America/Sao_Paulo")
        for f in r["response"]:
            alvo = estado["alvos"].get(str(f["fixture"]["id"]))
            if alvo:
                avaliar(alvo, f)
    estado["ultima"] = agora().isoformat()
    return len(ativos)


# ------------------------------ execução ------------------------------
def main():
    h = agora()
    try:
        if estado["dia_alvos"] != h.date().isoformat() and h.hour >= HORA_PRE_JOGO:
            pre_jogo()
        n = ao_vivo()
        print(f"[{h:%H:%M}] jogos ao vivo conferidos: {n} | consultas hoje: {estado['req']}")
    except LimiteAtingido:
        print("Limite diário da API atingido.")
    finally:
        salvar()
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        notificar("✅ Robô funcionando",
                  f"{len(estado['alvos'])} jogos vigiados hoje · {estado['req']} consultas usadas.", 3)


if __name__ == "__main__":
    main()
