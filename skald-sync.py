#!/usr/bin/env python3
"""Sincronização do Skald entre aparelhos (celular <-> PC), em 127.0.0.1:8098 atrás do nginx (/sync/*).

Sem conta/e-mail: um aparelho cria o "grupo" e recebe um CÓDIGO DE PAREAMENTO (8 letras, vale 10 min);
o outro aparelho digita o código e passa a compartilhar os mesmos dados.
Cada grupo guarda UM documento JSON (playlists, favoritos, histórico, tocando agora) com versão:
PUT só grava se versao_base == versão atual; senão devolve 409 com o atual para o app mesclar e reenviar.

  POST /sync/registrar                -> {id, segredo, codigo, expira}
  POST /sync/parear   {codigo}        -> {id, segredo}
  POST /sync/codigo   (autenticado)   -> {codigo, expira}       (parear mais um aparelho)
  GET  /sync/dados    (autenticado)   -> {versao, dados, atualizado}
  PUT  /sync/dados    {versao_base, dados} (autenticado) -> {versao} | 409 {versao, dados, atualizado}
  DELETE /sync/dados  (autenticado)   -> apaga o grupo
Autenticação: cabeçalhos X-Sync-Id e X-Sync-Segredo (guardado só o sha256 do segredo).
"""
import hashlib, hmac, json, os, re, secrets, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORTA = 8098
DIR = Path.home() / "skald-sync"
MAX_CORPO = 2 * 1024 * 1024
LIMITE_IP = 120            # pedidos por IP por hora (o app sincroniza no máximo a cada poucos minutos)
CODIGO_VALE = 600
ALFABETO = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sem 0/O/1/I para não confundir
ID_OK = re.compile(r"^[a-f0-9]{32}$")
MAX_HISTORICO = 2000
MAX_INT64 = (1 << 63) - 1
# shortcut: guarda os 100 últimos marcos recusados por grupo; aumentar se um grupo tiver mais limpezas no futuro que isso
MAX_MARCOS_RECUSADOS = 100
JANELA_LIMPEZA_LEGADA_MS = 120_000

LOCK_ESTADO = threading.Lock()
LOCK_GRUPOS = threading.Lock()
locks_grupos: dict[str, threading.Lock] = {}
por_ip: dict[str, list[float]] = {}
codigos: dict[str, tuple[str, float]] = {}  # codigo -> (id, expira)


def lock_grupo(gid: str) -> threading.Lock:
    with LOCK_GRUPOS:
        lk = locks_grupos.get(gid)
        if lk is None:
            lk = threading.Lock()
            locks_grupos[gid] = lk
        return lk


def agora_ms() -> int:
    return time.time_ns() // 1_000_000


def _validar_ts(valor, agora: int, permitir_zero: bool = True):
    if valor is None:
        return (True, None) if permitir_zero else (False, None)
    if isinstance(valor, bool) or not isinstance(valor, int):
        return (False, None)
    if valor < 0 or valor > MAX_INT64 or valor > agora:
        return (False, None)
    if valor == 0:
        return (True, None) if permitir_zero else (False, None)
    return (True, valor)


def _segundos(item: dict) -> int:
    s = item.get("segundos", 0)
    if isinstance(s, bool) or not isinstance(s, int):
        return 0
    return s if s > 0 else 0


def _tem_titulo(item: dict) -> bool:
    t = item.get("titulo")
    return isinstance(t, str) and t.strip() != ""


def _escolher_item(a: dict, b: dict) -> dict:
    sa, sb = _segundos(a), _segundos(b)
    if sa != sb:
        escolhido = dict(a if sa > sb else b)
    elif _tem_titulo(a) != _tem_titulo(b):
        escolhido = dict(a if _tem_titulo(a) else b)
    else:
        escolhido = dict(a)
    ra = a.get("restaurado_em") or 0
    rb = b.get("restaurado_em") or 0
    rmax = max(ra, rb)
    if rmax > 0:
        escolhido["restaurado_em"] = rmax
    else:
        escolhido.pop("restaurado_em", None)
    return escolhido


def _normalizar_lista_itens(itens, agora: int, estrito: bool) -> list[dict]:
    if not isinstance(itens, list):
        if estrito:
            raise ValueError("historico inválido")
        return []
    saida = []
    for raw in itens:
        if not isinstance(raw, dict):
            if estrito:
                raise ValueError("item inválido")
            continue
        item_id = raw.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            if estrito:
                raise ValueError("id inválido")
            continue
        # Zero = reprodução sem data, gravada por versões antigas do app: não descartar nem recusar.
        ok_q, _ = _validar_ts(raw.get("quando"), agora, permitir_zero=True)
        if not ok_q or raw.get("quando") is None:
            if estrito:
                raise ValueError("quando inválido")
            continue
        ok_r, r = _validar_ts(raw.get("restaurado_em"), agora, permitir_zero=True)
        if not ok_r:
            if estrito:
                raise ValueError("restaurado_em inválido")
            r = None
        item = dict(raw)
        if r is not None:
            item["restaurado_em"] = r
        else:
            item.pop("restaurado_em", None)
        saida.append(item)
    return saida


def normalizar(dados, anterior, agora_ms: int, estrito: bool = False) -> dict:
    if not isinstance(dados, dict):
        if estrito:
            raise ValueError("dados inválidos")
        dados = {}

    ok_m, dados_marco = _validar_ts(dados.get("historico_limpo_em"), agora_ms, permitir_zero=True)
    if not ok_m:
        if estrito:
            raise ValueError("historico_limpo_em inválido")
        dados_marco = None

    tem_historico = "historico" in dados
    itens_dados = _normalizar_lista_itens(dados["historico"], agora_ms, estrito) if tem_historico else []

    ant = anterior if isinstance(anterior, dict) else {}
    _, ant_marco = _validar_ts(ant.get("historico_limpo_em"), agora_ms, permitir_zero=True)
    itens_ant = _normalizar_lista_itens(ant["historico"], agora_ms, False) if "historico" in ant else []

    marcos = [m for m in (dados_marco, ant_marco) if m is not None]
    marco = max(marcos) if marcos else None

    ant_por_chave: dict[tuple[str, int], dict] = {}
    for item in itens_ant:
        chave = (item["id"], item["quando"])
        atual = ant_por_chave.get(chave)
        ant_por_chave[chave] = item if atual is None else _escolher_item(atual, item)

    por_chave: dict[tuple[str, int], dict] = {}
    for item in itens_dados:
        chave = (item["id"], item["quando"])
        atual = por_chave.get(chave)
        por_chave[chave] = item if atual is None else _escolher_item(atual, item)

    for chave, item in list(por_chave.items()):
        if chave in ant_por_chave:
            por_chave[chave] = _escolher_item(item, ant_por_chave[chave])

    for chave, ant_item in ant_por_chave.items():
        if chave in por_chave:
            continue
        # Omissão não apaga: só uma limpeza válida (filtro do marco abaixo) remove linhas.
        por_chave[chave] = dict(ant_item)

    itens = list(por_chave.values())
    if marco is not None:
        itens = [it for it in itens if max(it["quando"], it.get("restaurado_em") or 0) > marco]

    itens.sort(key=lambda it: (-it["quando"], it["id"]))
    itens = itens[:MAX_HISTORICO]

    res = dict(dados)
    if marco is not None:
        res["historico_limpo_em"] = marco
    else:
        res.pop("historico_limpo_em", None)
    if tem_historico or itens:
        res["historico"] = itens
    else:
        res.pop("historico", None)
    return res


def _sem_marco_recusado(doc: dict, dados, agora: int):
    """Marco visto no futuro fica recusado para sempre: o cliente antigo o reenvia até a hora dele chegar."""
    marco = dados.get("historico_limpo_em") if isinstance(dados, dict) else None
    if isinstance(marco, bool) or not isinstance(marco, int):
        return dados
    recusados = doc.get("marcos_recusados", [])
    if marco > agora and marco not in recusados:
        recusados = [*recusados, marco][-MAX_MARCOS_RECUSADOS:]
        doc["marcos_recusados"] = recusados
    if marco not in recusados:
        return dados
    return {k: v for k, v in dados.items() if k != "historico_limpo_em"}


def _sem_limpeza_atrasada(dados: dict, marco_atual: int, agora: int) -> dict:
    """Cliente antigo não informa o relógio: só a limpeza feita agora prova que a hora dele está certa."""
    marco = dados.get("historico_limpo_em")
    if isinstance(marco, bool) or not isinstance(marco, int):
        return dados
    if marco <= marco_atual or agora - marco <= JANELA_LIMPEZA_LEGADA_MS:
        return dados
    return {k: v for k, v in dados.items() if k != "historico_limpo_em"}


def _sanear_doc(gid: str, doc: dict, agora: int) -> dict:
    san = normalizar(_sem_marco_recusado(doc, doc["dados"], agora), None, agora, estrito=False)
    if san != doc["dados"]:
        doc["dados"] = san
        doc["versao"] = doc["versao"] + 1
        doc["atualizado"] = int(time.time())
        gravar(gid, doc)
    return doc


def h(segredo: str) -> str:
    return hashlib.sha256(segredo.encode()).hexdigest()


def arquivo(gid):
    return DIR / f"{gid}.json"


def carregar(gid):
    return json.loads(arquivo(gid).read_text())


def gravar(gid, doc):
    tmp = arquivo(gid).with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False))
    os.replace(tmp, arquivo(gid))


def novo_codigo(gid):
    with LOCK_ESTADO:
        agora = time.time()
        for c, (_, exp) in list(codigos.items()):
            if exp < agora:
                codigos.pop(c, None)
        c = "".join(secrets.choice(ALFABETO) for _ in range(8))
        codigos[c] = (gid, agora + CODIGO_VALE)
        return c, int(agora + CODIGO_VALE)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def responder(self, codigo, obj=None):
        corpo = json.dumps(obj, ensure_ascii=False).encode() if obj is not None else b""
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def limite(self):
        ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
        with LOCK_ESTADO:
            agora = time.time()
            j = [t for t in por_ip.get(ip, []) if agora - t < 3600]
            if len(j) >= LIMITE_IP:
                return False
            por_ip[ip] = j + [agora]
            return True

    def corpo(self):
        tam = int(self.headers.get("Content-Length") or 0)
        if not 0 <= tam <= MAX_CORPO:
            raise ValueError("grande")
        return json.loads(self.rfile.read(tam) or b"{}")

    def autenticado(self):
        gid = self.headers.get("X-Sync-Id", "")
        seg = self.headers.get("X-Sync-Segredo", "")
        if not ID_OK.match(gid) or not arquivo(gid).exists():
            return None
        doc = carregar(gid)
        return (gid, doc) if hmac.compare_digest(doc["segredo_sha256"], h(seg)) else None

    def tratar(self, metodo):
        if not self.path.startswith("/sync/"):
            return self.responder(404)
        if not self.limite():
            return self.responder(429, {"erro": "muitos pedidos"})
        rota = self.path.split("?")[0]
        try:
            if metodo == "POST" and rota == "/sync/registrar":
                gid, seg = secrets.token_hex(16), secrets.token_urlsafe(32)
                with lock_grupo(gid):
                    gravar(gid, {"segredo_sha256": h(seg), "versao": 0, "dados": {}, "atualizado": 0, "criado": int(time.time())})
                c, exp = novo_codigo(gid)
                return self.responder(200, {"id": gid, "segredo": seg, "codigo": c, "expira": exp})
            if metodo == "POST" and rota == "/sync/parear":
                b = self.corpo()
                if not isinstance(b, dict):
                    raise ValueError("pedido inválido")
                c = str(b.get("codigo", "")).strip().upper().replace("-", "")
                with LOCK_ESTADO:
                    gid, exp = codigos.get(c, (None, 0))
                    if not gid or exp < time.time():
                        return self.responder(404, {"erro": "código inválido ou expirado"})
                    codigos.pop(c, None)
                seg = secrets.token_urlsafe(32)  # cada aparelho tem o seu segredo? simplifica: grupo tem 1 segredo
                with lock_grupo(gid):
                    if not arquivo(gid).exists():
                        return self.responder(404, {"erro": "código inválido ou expirado"})
                    doc = carregar(gid)
                    doc.setdefault("segredos_extra", []).append(h(seg))
                    gravar(gid, doc)
                return self.responder(200, {"id": gid, "segredo": seg})
            gid = self.headers.get("X-Sync-Id", "")
            if not ID_OK.match(gid) or not arquivo(gid).exists():
                return self.responder(401, {"erro": "não autenticado"})
            usa_tempo = (self.headers.get("X-History-Time") or "").strip() == "1"
            with lock_grupo(gid):
                auth = self.autenticado_multi()
                if not auth:
                    return self.responder(401, {"erro": "não autenticado"})
                _, doc = auth
                if metodo == "POST" and rota == "/sync/codigo":
                    c, exp = novo_codigo(gid)
                    return self.responder(200, {"codigo": c, "expira": exp})
                if metodo == "GET" and rota == "/sync/dados":
                    agora = agora_ms()
                    doc = _sanear_doc(gid, doc, agora)
                    resp = {k: doc[k] for k in ("versao", "dados", "atualizado")}
                    if usa_tempo:
                        resp["tempo_historico"] = 1
                        resp["agora_servidor_ms"] = agora
                    return self.responder(200, resp)
                if metodo == "PUT" and rota == "/sync/dados":
                    b = self.corpo()
                    if not isinstance(b, dict) or not isinstance(b.get("dados"), dict):
                        return self.responder(400, {"erro": "dados inválidos"})
                    agora = agora_ms()
                    if usa_tempo:
                        normalizar(b["dados"], None, agora, estrito=True)
                    recusados = doc.get("marcos_recusados")
                    dados = _sem_marco_recusado(doc, b["dados"], agora)
                    if isinstance(b.get("versao_base"), bool) or b.get("versao_base") != doc["versao"]:
                        if doc.get("marcos_recusados") != recusados:
                            gravar(gid, doc)
                        doc = _sanear_doc(gid, doc, agora)
                        resp = {k: doc[k] for k in ("versao", "dados", "atualizado")}
                        if usa_tempo:
                            resp["tempo_historico"] = 1
                            resp["agora_servidor_ms"] = agora
                        return self.responder(409, resp)
                    anterior = normalizar(_sem_marco_recusado(doc, doc["dados"], agora), None, agora, estrito=False)
                    if not usa_tempo:
                        dados = _sem_limpeza_atrasada(dados, anterior.get("historico_limpo_em") or 0, agora)
                    doc["dados"] = normalizar(dados, anterior, agora, estrito=usa_tempo)
                    doc["versao"] = doc["versao"] + 1
                    doc["atualizado"] = int(time.time())
                    gravar(gid, doc)
                    resp = {"versao": doc["versao"]}
                    if usa_tempo:
                        resp["tempo_historico"] = 1
                        resp["agora_servidor_ms"] = agora
                    return self.responder(200, resp)
                if metodo == "DELETE" and rota == "/sync/dados":
                    arquivo(gid).unlink(missing_ok=True)
                    return self.responder(204)
        except (ValueError, json.JSONDecodeError):
            return self.responder(400, {"erro": "pedido inválido"})
        return self.responder(404)

    def autenticado_multi(self):
        gid = self.headers.get("X-Sync-Id", "")
        seg = self.headers.get("X-Sync-Segredo", "")
        if not ID_OK.match(gid) or not arquivo(gid).exists():
            return None
        doc = carregar(gid)
        alvo = h(seg)
        validos = [doc["segredo_sha256"], *doc.get("segredos_extra", [])]
        return (gid, doc) if any(hmac.compare_digest(v, alvo) for v in validos) else None

    def do_GET(self):
        self.tratar("GET")

    def do_POST(self):
        self.tratar("POST")

    def do_PUT(self):
        self.tratar("PUT")

    def do_DELETE(self):
        self.tratar("DELETE")


if __name__ == "__main__":
    DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR, 0o700)
    ThreadingHTTPServer(("127.0.0.1", PORTA), H).serve_forever()
