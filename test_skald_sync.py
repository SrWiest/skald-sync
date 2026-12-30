import importlib.util
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

MOD_PATH = Path(__file__).with_name("skald-sync.py")
spec = importlib.util.spec_from_file_location("skald_sync", MOD_PATH)
skald = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skald)


class RelogioControlado:
    def __init__(self, inicial_ms: int = 1_700_000_000_000):
        self.agora_ms = inicial_ms

    def time_ns(self) -> int:
        return self.agora_ms * 1_000_000

    def time(self) -> float:
        return self.agora_ms / 1000.0

    def avancar(self, delta_ms: int):
        self.agora_ms += delta_ms


class SkaldSyncBaseTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.relogio = RelogioControlado(1_700_000_000_000)

        self.orig_dir = skald.DIR
        skald.DIR = Path(self.tmpdir.name)
        skald.por_ip.clear()
        skald.codigos.clear()
        skald.locks_grupos.clear()

        self.p_ns = mock.patch.object(skald.time, "time_ns", side_effect=self.relogio.time_ns)
        self.p_s = mock.patch.object(skald.time, "time", side_effect=self.relogio.time)
        self.p_ns.start()
        self.p_s.start()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), skald.H)
        self.porta = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=2)
        self.p_s.stop()
        self.p_ns.stop()
        skald.DIR = self.orig_dir
        self.tmpdir.cleanup()

    def req(self, metodo: str, rota: str, corpo=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if corpo is not None:
            data = json.dumps(corpo).encode()
            hdrs.setdefault("Content-Type", "application/json")
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.porta}{rota}",
            data=data,
            headers=hdrs,
            method=metodo,
        )
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, (json.loads(raw) if raw else None)

    def registrar(self):
        st, body = self.req("POST", "/sync/registrar")
        self.assertEqual(st, 200)
        return body

    def auth_headers(self, creds, novo: bool = False):
        h = {"X-Sync-Id": creds["id"], "X-Sync-Segredo": creds["segredo"]}
        if novo:
            h["X-History-Time"] = "1"
        return h


class TestNormalizarUnitario(unittest.TestCase):
    def test_validacao_antes_do_maximo_e_preservacao_campos(self):
        agora = 10_000
        ant = {
            "formato": 1,
            "historico_limpo_em": agora + 500,  # futuro inválido no anterior
            "historico": [
                {"id": "a", "quando": 5000, "restaurado_em": agora + 1},
                {"id": "b", "quando": 4000, "restaurado_em": 7000},
                {"id": "c", "quando": agora + 1},
            ],
        }
        dados = {
            "formato": 1,
            "playlists": [{"id": "p1"}],
            "favoritos": [],
            "tocando": None,
            "extra": "ok",
            "historico_limpo_em": 6000,
            "historico": [],
        }
        res = skald.normalizar(dados, ant, agora)
        self.assertEqual(res["historico_limpo_em"], 6000)
        self.assertEqual(res["playlists"], [{"id": "p1"}])
        self.assertEqual(res["extra"], "ok")
        # Apenas "b" preservado (restaurado_em=7000 > 6000). "a" e "c" descartados.
        self.assertEqual(len(res["historico"]), 1)
        self.assertEqual(res["historico"][0]["id"], "b")
        self.assertEqual(res["historico"][0]["restaurado_em"], 7000)

    def test_deduplicacao_ordenacao_e_limite_2000(self):
        agora = 100_000
        itens = [{"id": f"m{i:04d}", "quando": 1000 + i} for i in range(2500)]
        # Duplicata com mais segundos e maior restaurado_em
        itens.append({"id": "m2499", "quando": 3499, "segundos": 120, "titulo": "T", "restaurado_em": 5000})
        itens.append({"id": "m2499", "quando": 3499, "segundos": 10, "titulo": "", "restaurado_em": 9000})
        # Empate de quando ordena por id crescente
        itens.append({"id": "aaa", "quando": 3499})
        res = skald.normalizar({"historico": itens}, None, agora)
        self.assertEqual(len(res["historico"]), 2000)
        self.assertEqual(res["historico"][0]["id"], "aaa")
        self.assertEqual(res["historico"][1]["id"], "m2499")
        self.assertEqual(res["historico"][1]["segundos"], 120)
        self.assertEqual(res["historico"][1]["restaurado_em"], 9000)

    def test_empate_marco_exclui_menor_ou_igual(self):
        agora = 20_000
        dados = {
            "historico_limpo_em": 5000,
            "historico": [
                {"id": "q_igual", "quando": 5000},
                {"id": "q_maior", "quando": 5001},
                {"id": "r_igual", "quando": 1000, "restaurado_em": 5000},
                {"id": "r_maior", "quando": 1000, "restaurado_em": 5001},
            ],
        }
        res = skald.normalizar(dados, None, agora)
        ids = {it["id"] for it in res["historico"]}
        self.assertEqual(ids, {"q_maior", "r_maior"})


class TestProtocoloECompatibilidade(SkaldSyncBaseTest):
    def test_rotas_auth_e_respostas_sem_cabecalho(self):
        creds = self.registrar()
        # Sem auth -> 401
        st, _ = self.req("GET", "/sync/dados")
        self.assertEqual(st, 401)
        # Rota inexistente -> 404
        st, _ = self.req("GET", "/outro")
        self.assertEqual(st, 404)

        # GET sem cabeçalho: envelope antigo sem tempo_historico/agora_servidor_ms
        st, g = self.req("GET", "/sync/dados", headers=self.auth_headers(creds, novo=False))
        self.assertEqual(st, 200)
        self.assertEqual(set(g.keys()), {"versao", "dados", "atualizado"})
        self.assertEqual(g["versao"], 0)

        # PUT sem cabeçalho: 200 antigo
        payload = {"formato": 1, "historico": [{"id": "t1", "quando": self.relogio.agora_ms - 1000}]}
        st, p = self.req(
            "PUT",
            "/sync/dados",
            {"versao_base": 0, "dados": payload},
            headers=self.auth_headers(creds, novo=False),
        )
        self.assertEqual(st, 200)
        self.assertEqual(p, {"versao": 1})

        # 409 sem cabeçalho: envelope antigo
        st, c = self.req(
            "PUT",
            "/sync/dados",
            {"versao_base": 0, "dados": payload},
            headers=self.auth_headers(creds, novo=False),
        )
        self.assertEqual(st, 409)
        self.assertEqual(set(c.keys()), {"versao", "dados", "atualizado"})

        # DELETE
        st, _ = self.req("DELETE", "/sync/dados", headers=self.auth_headers(creds))
        self.assertEqual(st, 204)
        st, _ = self.req("GET", "/sync/dados", headers=self.auth_headers(creds))
        self.assertEqual(st, 401)

    def test_cabecalho_x_history_time_em_get_put_e_409(self):
        creds = self.registrar()
        hdrs = self.auth_headers(creds, novo=True)

        st, g = self.req("GET", "/sync/dados", headers=hdrs)
        self.assertEqual(st, 200)
        self.assertEqual(g["tempo_historico"], 1)
        self.assertEqual(g["agora_servidor_ms"], self.relogio.agora_ms)

        self.relogio.avancar(250)
        st, p = self.req(
            "PUT",
            "/sync/dados",
            {"versao_base": 0, "dados": {"formato": 1, "historico": []}},
            headers=hdrs,
        )
        self.assertEqual(st, 200)
        self.assertEqual(p, {"versao": 1, "tempo_historico": 1, "agora_servidor_ms": self.relogio.agora_ms})

        self.relogio.avancar(250)
        st, c = self.req(
            "PUT",
            "/sync/dados",
            {"versao_base": 0, "dados": {"formato": 1, "historico": []}},
            headers=hdrs,
        )
        self.assertEqual(st, 409)
        self.assertEqual(c["versao"], 1)
        self.assertEqual(c["tempo_historico"], 1)
        self.assertEqual(c["agora_servidor_ms"], self.relogio.agora_ms)


class TestDocumentoAntigoESaneamento(SkaldSyncBaseTest):
    def test_saneamento_persistido_no_get_impede_futuro_ganhar_validade(self):
        creds = self.registrar()
        agora = self.relogio.agora_ms
        # Grava documento legado corrompido diretamente no disco (como antes do upgrade)
        doc = skald.carregar(creds["id"])
        doc["versao"] = 3
        doc["dados"] = {
            "formato": 1,
            "historico_limpo_em": agora + 1,  # 1 ms no futuro
            "historico": [
                {"id": "futuro", "quando": agora + 1},
                {"id": "rest_futuro", "quando": 1000, "restaurado_em": agora + 1},
                {"id": "malformado", "quando": True},
                {"id": "valido", "quando": agora - 5000},
            ],
        }
        skald.gravar(creds["id"], doc)

        # GET saneia e avança versão para 4
        st, g = self.req("GET", "/sync/dados", headers=self.auth_headers(creds, novo=True))
        self.assertEqual(st, 200)
        self.assertEqual(g["versao"], 4)
        self.assertNotIn("historico_limpo_em", g["dados"])
        self.assertEqual([(it["id"], it.get("restaurado_em")) for it in g["dados"]["historico"]], [
            ("valido", None),
            ("rest_futuro", None),
        ])

        # Avança o relógio além do antigo +1 ms; o dado futuro foi removido e não ressuscita
        self.relogio.avancar(10_000)
        st, g2 = self.req("GET", "/sync/dados", headers=self.auth_headers(creds, novo=True))
        self.assertEqual(st, 200)
        self.assertEqual(g2["versao"], 4)  # Já saneado, não avança novamente
        self.assertEqual([it["id"] for it in g2["dados"]["historico"]], ["valido", "rest_futuro"])

    def test_saneamento_persistido_no_409(self):
        creds = self.registrar()
        agora = self.relogio.agora_ms
        doc = skald.carregar(creds["id"])
        doc["versao"] = 2
        doc["dados"] = {
            "formato": 1,
            "historico": [
                {"id": "futuro", "quando": agora + 1},
                {"id": "ok", "quando": 1000},
            ],
        }
        skald.gravar(creds["id"], doc)

        st, c = self.req(
            "PUT",
            "/sync/dados",
            {"versao_base": 1, "dados": {"formato": 1, "historico": []}},
            headers=self.auth_headers(creds, novo=True),
        )
        self.assertEqual(st, 409)
        self.assertEqual(c["versao"], 3)
        self.assertEqual([it["id"] for it in c["dados"]["historico"]], ["ok"])


class TestValidacaoEClientesLegado(SkaldSyncBaseTest):
    def test_put_novo_rejeita_futuro_1ms_e_malformados_sem_gravar(self):
        creds = self.registrar()
        hdrs = self.auth_headers(creds, novo=True)
        agora = self.relogio.agora_ms

        # Grava estado inicial válido (versão 1)
        st, _ = self.req(
            "PUT",
            "/sync/dados",
            {"versao_base": 0, "dados": {"formato": 1, "historico": [{"id": "base", "quando": 1000}]}},
            headers=hdrs,
        )
        self.assertEqual(st, 200)

        invalidos = [
            # Futuro de 1 ms nos três campos
            {"historico_limpo_em": agora + 1, "historico": []},
            {"historico": [{"id": "x", "quando": agora + 1}]},
            {"historico": [{"id": "x", "quando": 1000, "restaurado_em": agora + 1}]},
            # Booleanos
            {"historico_limpo_em": True, "historico": []},
            {"historico_limpo_em": False, "historico": []},
            {"historico": [{"id": "x", "quando": True}]},
            {"historico": [{"id": "x", "quando": 1000, "restaurado_em": True}]},
            # Frações
            {"historico_limpo_em": 1000.5, "historico": []},
            {"historico_limpo_em": 1000.0, "historico": []},
            {"historico": [{"id": "x", "quando": 1000.5}]},
            {"historico": [{"id": "x", "quando": 1000, "restaurado_em": 1500.2}]},
            # Negativos / zero em quando / strings / overflow int64
            {"historico_limpo_em": -1, "historico": []},
            {"historico_limpo_em": "1000", "historico": []},
            {"historico_limpo_em": 1 << 63, "historico": []},
            {"historico": [{"id": "x", "quando": -5}]},
            {"historico": [{"id": "x", "quando": "1000"}]},
            {"historico": [{"id": "x", "quando": None}]},
            {"historico": [{"id": "x", "quando": 1 << 63}]},
            {"historico": [{"id": "x", "quando": 1000, "restaurado_em": -1}]},
            {"historico": [{"id": "x", "quando": 1000, "restaurado_em": "2000"}]},
            {"historico": [{"id": "x", "quando": 1000, "restaurado_em": 1 << 63}]},
            {"historico": "nao_lista"},
            {"historico": [{"id": "", "quando": 1000}]},
        ]
        for payload in invalidos:
            with self.subTest(payload=payload):
                st, _ = self.req("PUT", "/sync/dados", {"versao_base": 1, "dados": payload}, headers=hdrs)
                self.assertEqual(st, 400)

        # Sem gravação: versão e dados intactos
        st, g = self.req("GET", "/sync/dados", headers=hdrs)
        self.assertEqual(st, 200)
        self.assertEqual(g["versao"], 1)
        self.assertEqual(g["dados"]["historico"], [{"id": "base", "quando": 1000}])

    def test_put_novo_aceita_agora_exato_e_zero_como_sem_marco(self):
        creds = self.registrar()
        hdrs = self.auth_headers(creds, novo=True)
        agora = self.relogio.agora_ms
        st, _ = self.req(
            "PUT",
            "/sync/dados",
            {
                "versao_base": 0,
                "dados": {
                    "formato": 1,
                    "historico_limpo_em": 0,
                    "historico": [{"id": "exato", "quando": agora, "restaurado_em": 0}],
                },
            },
            headers=hdrs,
        )
        self.assertEqual(st, 200)
        st, g = self.req("GET", "/sync/dados", headers=hdrs)
        self.assertEqual(st, 200)
        self.assertNotIn("historico_limpo_em", g["dados"])
        self.assertEqual(g["dados"]["historico"], [{"id": "exato", "quando": agora}])

    def test_put_legado_preserva_marco_restauracao_e_linhas_restauradas_omitidas(self):
        creds = self.registrar()
        hdr_novo = self.auth_headers(creds, novo=True)
        hdr_antigo = self.auth_headers(creds, novo=False)

        # Cliente novo grava limpeza=5000 e duas faixas restauradas válidas
        st, _ = self.req(
            "PUT",
            "/sync/dados",
            {
                "versao_base": 0,
                "dados": {
                    "formato": 1,
                    "historico_limpo_em": 5000,
                    "historico": [
                        {"id": "rest1", "quando": 2000, "segundos": 180, "titulo": "R1", "restaurado_em": 7000},
                        {"id": "rest2", "quando": 3000, "segundos": 90, "titulo": "R2", "restaurado_em": 8000},
                        {"id": "normal", "quando": 6000, "segundos": 60, "titulo": "N"},
                    ],
                },
            },
            headers=hdr_novo,
        )
        self.assertEqual(st, 200)

        # Cliente antigo/desktop envia PUT:
        # - omite historico_limpo_em (ou envia menor)
        # - reduz segundos e omite restaurado_em de rest1
        # - omite completamente rest2 (por ver quando <= 5000)
        # - omite normal (sem limpeza válida que a cubra -> continua)
        # - envia item futuro inválido (legado: apenas exclui item inválido)
        st, p = self.req(
            "PUT",
            "/sync/dados",
            {
                "versao_base": 1,
                "dados": {
                    "formato": 1,
                    "historico_limpo_em": 1000,  # regressão
                    "historico": [
                        {"id": "rest1", "quando": 2000, "segundos": 0},  # reduzido, sem restaurado_em
                        {"id": "nova", "quando": 9000, "segundos": 30},
                        {"id": "inval_futuro", "quando": self.relogio.agora_ms + 1},
                    ],
                },
            },
            headers=hdr_antigo,
        )
        self.assertEqual(st, 200)

        st, g = self.req("GET", "/sync/dados", headers=hdr_novo)
        self.assertEqual(st, 200)
        self.assertEqual(g["dados"]["historico_limpo_em"], 5000)
        itens = {it["id"]: it for it in g["dados"]["historico"]}
        self.assertEqual(set(itens.keys()), {"nova", "rest2", "rest1", "normal"})
        self.assertEqual(itens["rest1"]["restaurado_em"], 7000)
        self.assertEqual(itens["rest1"]["segundos"], 180)
        self.assertEqual(itens["rest2"]["restaurado_em"], 8000)

    def test_put_legado_com_limpeza_no_futuro_nao_apaga_historico(self):
        creds = self.registrar()
        agora = self.relogio.agora_ms
        base = [{"id": "a", "quando": agora - 1000}]
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 0, "dados": {"historico": base}},
                         headers=self.auth_headers(creds, novo=True))
        self.assertEqual(st, 200)
        hdr = self.auth_headers(creds)
        futuro = {"historico_limpo_em": agora + 7_200_000, "historico": []}
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 1, "dados": futuro}, headers=hdr)
        self.assertEqual(st, 200)
        st, g = self.req("GET", "/sync/dados", headers=hdr)
        self.assertEqual(g["dados"], {"historico": base})
        # Limpeza com data válida continua apagando.
        valida = {"historico_limpo_em": agora, "historico": []}
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 2, "dados": valida}, headers=hdr)
        self.assertEqual(st, 200)
        st, g = self.req("GET", "/sync/dados", headers=hdr)
        self.assertEqual(g["dados"], {"historico_limpo_em": agora, "historico": []})

    def test_marco_futuro_recusado_continua_recusado_depois_que_a_hora_passa(self):
        creds = self.registrar()
        hdr = self.auth_headers(creds)
        marco = self.relogio.agora_ms + 7_200_000
        legado = {"historico_limpo_em": marco, "historico": []}
        for versao_base, esperado in ((9, 409), (0, 200)):  # o 409 também conta como recusa
            st, _ = self.req("PUT", "/sync/dados", {"versao_base": versao_base, "dados": legado}, headers=hdr)
            self.assertEqual(st, esperado)
        self.relogio.avancar(3_600_000)
        base = [{"id": "a", "quando": self.relogio.agora_ms}]
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 1, "dados": {"historico": base}},
                         headers=self.auth_headers(creds, novo=True))
        self.assertEqual(st, 200)
        self.relogio.avancar(3_900_000)
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 2, "dados": legado}, headers=hdr)
        self.assertEqual(st, 200)
        st, g = self.req("GET", "/sync/dados", headers=hdr)
        self.assertEqual(g["dados"], {"historico": base})

    def test_reproducao_sem_data_e_preservada(self):
        creds = self.registrar()
        sem_data = [{"id": "x", "quando": 0}]
        for versao, novo in ((0, False), (1, True)):
            hdr = self.auth_headers(creds, novo=novo)
            st, _ = self.req("PUT", "/sync/dados", {"versao_base": versao, "dados": {"historico": sem_data}}, headers=hdr)
            self.assertEqual(st, 200)
            st, g = self.req("GET", "/sync/dados", headers=hdr)
            self.assertEqual((g["versao"], g["dados"]), (versao + 1, {"historico": sem_data}))

    def test_limpeza_antiga_atrasada_nao_apaga_historico_de_outro_aparelho(self):
        creds = self.registrar()
        base = [{"id": "b", "quando": self.relogio.agora_ms - 7_200_000}]
        self.req("PUT", "/sync/dados", {"versao_base": 0, "dados": {"historico": base}},
                 headers=self.auth_headers(creds, novo=True))
        hdr = self.auth_headers(creds)
        # Limpou offline com o relógio adiantado; o servidor só a vê quando a hora dela já passou.
        nova = {"id": "a", "quando": self.relogio.agora_ms - 1000}
        dados = {"historico_limpo_em": self.relogio.agora_ms - 3_600_000, "historico": [nova]}
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 1, "dados": dados}, headers=hdr)
        self.assertEqual(st, 200)
        st, g = self.req("GET", "/sync/dados", headers=hdr)
        self.assertEqual(g["dados"], {"historico": [nova, *base]})

    def test_marco_futuro_visto_so_no_409_continua_recusado(self):
        creds = self.registrar()
        hdr = self.auth_headers(creds)
        base = [{"id": "a", "quando": self.relogio.agora_ms}]
        self.req("PUT", "/sync/dados", {"versao_base": 0, "dados": {"historico": base}}, headers=hdr)
        legado = {"historico_limpo_em": self.relogio.agora_ms + 1000, "historico": []}
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 0, "dados": legado}, headers=hdr)
        self.assertEqual(st, 409)
        self.relogio.avancar(2000)
        st, _ = self.req("PUT", "/sync/dados", {"versao_base": 1, "dados": legado}, headers=hdr)
        self.assertEqual(st, 200)
        st, g = self.req("GET", "/sync/dados", headers=hdr)
        self.assertEqual(g["dados"], {"historico": base})


class TestConcorrencia(SkaldSyncBaseTest):
    def test_dois_put_simultaneos_mesma_versao_um_409(self):
        creds = self.registrar()
        hdrs = self.auth_headers(creds, novo=True)
        barreira = threading.Barrier(2)
        resultados = []
        lock_r = threading.Lock()

        def worker(idx: int):
            barreira.wait(timeout=5)
            st, body = self.req(
                "PUT",
                "/sync/dados",
                {
                    "versao_base": 0,
                    "dados": {"formato": 1, "historico": [{"id": f"m{idx}", "quando": 1000 + idx}]},
                },
                headers=hdrs,
            )
            with lock_r:
                resultados.append((st, body))

        t1 = threading.Thread(target=worker, args=(1,))
        t2 = threading.Thread(target=worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        statuses = sorted(st for st, _ in resultados)
        self.assertEqual(statuses, [200, 409])
        for st, body in resultados:
            self.assertEqual(body["tempo_historico"], 1)
            self.assertEqual(body["agora_servidor_ms"], self.relogio.agora_ms)

    def test_pareamento_e_exclusao_concorrentes_com_put(self):
        creds = self.registrar()
        st, cod_resp = self.req("POST", "/sync/codigo", headers=self.auth_headers(creds))
        self.assertEqual(st, 200)
        codigo = cod_resp["codigo"]

        barreira = threading.Barrier(2)
        res_parear = []
        res_put = []

        def faz_parear():
            barreira.wait(timeout=5)
            res_parear.append(self.req("POST", "/sync/parear", {"codigo": codigo}))

        def faz_put():
            barreira.wait(timeout=5)
            res_put.append(
                self.req(
                    "PUT",
                    "/sync/dados",
                    {"versao_base": 0, "dados": {"formato": 1, "historico": [{"id": "x", "quando": 1000}]}},
                    headers=self.auth_headers(creds, novo=True),
                )
            )

        t1 = threading.Thread(target=faz_parear)
        t2 = threading.Thread(target=faz_put)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(res_parear[0][0], 200)
        self.assertEqual(res_put[0][0], 200)
        # Ambos o segredo pareado e os dados do PUT devem existir juntos
        creds2 = res_parear[0][1]
        st, g = self.req("GET", "/sync/dados", headers=self.auth_headers(creds2, novo=True))
        self.assertEqual(st, 200)
        self.assertEqual(g["versao"], 1)
        self.assertEqual(g["dados"]["historico"][0]["id"], "x")

        # Exclusão concorrente com GET/PUT não ressuscita arquivo nem gera 500
        barreira2 = threading.Barrier(2)
        res_del = []
        res_get = []

        def faz_del():
            barreira2.wait(timeout=5)
            res_del.append(self.req("DELETE", "/sync/dados", headers=self.auth_headers(creds)))

        def faz_get():
            barreira2.wait(timeout=5)
            res_get.append(self.req("GET", "/sync/dados", headers=self.auth_headers(creds, novo=True)))

        t3 = threading.Thread(target=faz_del)
        t4 = threading.Thread(target=faz_get)
        t3.start()
        t4.start()
        t3.join(timeout=5)
        t4.join(timeout=5)

        self.assertEqual(res_del[0][0], 204)
        self.assertIn(res_get[0][0], (200, 401))
        self.assertFalse(skald.arquivo(creds["id"]).exists())


if __name__ == "__main__":
    unittest.main()
