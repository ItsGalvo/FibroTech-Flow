import csv
import importlib
import io
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import closing
from datetime import datetime
from unittest.mock import MagicMock

from bs4 import BeautifulSoup

PROJETO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJETO_DIR not in sys.path:
    sys.path.insert(0, PROJETO_DIR)

USANDO_FLASK_REAL = True
try:
    import flask  # noqa: F401
except ImportError:
    USANDO_FLASK_REAL = False
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    # Stub mínimo de Flask para permitir testar app.py e Jinja2 em ambientes sem Flask instalado
    flask_stub = types.ModuleType("flask")

    class _RequestStub:
        def __init__(self):
            self.args = {}

    _request_stub = _RequestStub()

    class _ResponseStub:
        def __init__(self, response="", status=200, mimetype="text/html", headers=None):
            self.status_code = status
            self.mimetype = mimetype
            self.headers = headers or {}
            if isinstance(response, (str, bytes)):
                self._chunks = [response]
            else:
                self._chunks = list(response)

        def get_data(self, as_text=False):
            dados = b"".join(
                c.encode("utf-8") if isinstance(c, str) else c for c in self._chunks
            )
            return dados.decode("utf-8") if as_text else dados

        @property
        def json(self):
            return json.loads(self.get_data(as_text=True))

    class _FlaskStub:
        def __init__(self, import_name):
            self.import_name = import_name
            self.config = {}
            self.routes = {}

        def route(self, rule, **_kwargs):
            def decorator(fn):
                self.routes[rule] = fn
                return fn
            return decorator

        def test_client(self):
            app_ref = self

            class _Client:
                def get(self, path, query_string=None):
                    from urllib.parse import parse_qs, urlsplit

                    parsed = urlsplit(path)
                    qs = parse_qs(parsed.query, keep_blank_values=True)
                    args = {k: v[-1] for k, v in qs.items()}
                    if query_string:
                        for k, v in query_string.items():
                            if v is not None:
                                args[k] = str(v)
                    _request_stub.args = args
                    fn = app_ref.routes[parsed.path]
                    res = fn()
                    if isinstance(res, tuple):
                        body, status = res
                        if isinstance(body, _ResponseStub):
                            body.status_code = status
                            return body
                        return _ResponseStub(body, status=status)
                    if isinstance(res, _ResponseStub):
                        return res
                    return _ResponseStub(res, status=200)

            return _Client()

    def _url_for(endpoint, **values):
        from urllib.parse import urlencode

        mapa = {
            "index": "/",
            "api_dados": "/api/dados",
            "exportar": "/exportar",
            "health": "/health",
        }
        if endpoint == "static":
            return f"/static/{values.get('filename', '')}"
        base = mapa.get(endpoint, f"/{endpoint}")
        limpos = {k: v for k, v in values.items() if v is not None}
        return f"{base}?{urlencode(limpos)}" if limpos else base

    _jinja_env = Environment(
        loader=FileSystemLoader(os.path.join(PROJETO_DIR, "templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    _jinja_env.globals["url_for"] = _url_for

    def _render_template(template_name, **context):
        return _jinja_env.get_template(template_name).render(**context)

    def _jsonify(obj):
        return _ResponseStub(json.dumps(obj), mimetype="application/json")

    flask_stub.Flask = _FlaskStub
    flask_stub.Response = _ResponseStub
    flask_stub.jsonify = _jsonify
    flask_stub.render_template = _render_template
    flask_stub.request = _request_stub
    sys.modules["flask"] = flask_stub

import app as fib_app  # noqa: E402
import coletor as fib_coletor  # noqa: E402


class TestColetor(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "teste_coletor.db")
        fib_coletor.SENSOR_MPU_OK = False
        fib_coletor.SENSOR_HX711_OK = False
        fib_coletor.SENSOR_PIR_OK = False
        fib_coletor.sensor_mpu = None
        fib_coletor.hx = None
        fib_coletor.GPIO = None
        fib_coletor._gpio_ativo = False

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_inicializar_banco_e_gravar_leitura(self):
        fib_coletor.inicializar_banco(self.db_path)
        fib_coletor.gravar_leitura("Quartzo", 123.456, 48.21, 1, rpm=900, db_path=self.db_path)
        fib_coletor.gravar_leitura(None, float("nan"), -10, 0, rpm="invalido", db_path=self.db_path)

        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute(
                "SELECT material, peso, frequencia_hz, presenca, rpm FROM leituras ORDER BY id"
            ).fetchall()

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], ("Quartzo", 123.46, 48.21, 1, 900))
        self.assertEqual(rows[1], (fib_coletor.MATERIAL_ATUAL, 0.0, 0.0, 0, 0))

    def test_simulacao_retorna_valores_validos(self):
        for _ in range(5):
            hz = fib_coletor.ler_hz()
            peso = fib_coletor.ler_peso()
            presenca = fib_coletor.ler_presenca()
            self.assertTrue(math.isfinite(hz) and hz >= 0.0)
            self.assertTrue(math.isfinite(peso) and peso >= 0.0)
            self.assertIn(presenca, (0, 1))

    def test_estimar_frequencia_hz_parado_com_gravidade(self):
        amostras = [(0.01 * (i % 3), -0.01, 9.81 + 0.01 * (i % 2)) for i in range(32)]
        self.assertEqual(fib_coletor.estimar_frequencia_hz(amostras, 100.0), 0.0)

    def test_estimar_frequencia_hz_senoides_sinteticas(self):
        fs = 100.0
        n = 40
        for freq_esperada in (25.0, 15.5, 38.0):
            amostras = [
                (
                    3.0 * math.sin(2.0 * math.pi * freq_esperada * (i / fs)),
                    0.0,
                    9.81,
                )
                for i in range(n)
            ]
            estimada = fib_coletor.estimar_frequencia_hz(amostras, fs)
            self.assertAlmostEqual(estimada, freq_esperada, delta=1.5)

    def test_resiliencia_a_falhas_de_sensores_hardware(self):
        mpu_mock = MagicMock()
        mpu_mock.get_accel_data.side_effect = OSError("Remote I/O error")
        fib_coletor.sensor_mpu = mpu_mock
        fib_coletor.SENSOR_MPU_OK = True
        self.assertEqual(fib_coletor.ler_hz(), 0.0)

        hx_mock = MagicMock()
        fib_coletor.hx = hx_mock
        fib_coletor.SENSOR_HX711_OK = True
        fib_coletor._hx_modo_raw = False
        for retorno in (None, False, float("nan"), -42.5):
            hx_mock.get_weight_mean.return_value = retorno
            self.assertEqual(fib_coletor.ler_peso(), 0.0)
        hx_mock.get_weight_mean.return_value = 345.678
        self.assertEqual(fib_coletor.ler_peso(), 345.68)
        hx_mock.get_weight_mean.side_effect = RuntimeError("Timeout HX711")
        self.assertEqual(fib_coletor.ler_peso(), 0.0)

        # Modo get_raw_data (API instalada na Raspberry Pi)
        hx_raw_mock = MagicMock()
        fib_coletor.hx = hx_raw_mock
        fib_coletor._hx_modo_raw = True
        fib_coletor._hx_tara_raw = 10000.0
        escala_anterior = fib_coletor.HX711_SCALE_RATIO
        fib_coletor.HX711_SCALE_RATIO = 400.0
        try:
            hx_raw_mock.get_raw_data.return_value = 50000.0
            self.assertEqual(fib_coletor.ler_peso(), 100.0)
            hx_raw_mock.get_raw_data.return_value = None
            self.assertEqual(fib_coletor.ler_peso(), 0.0)
        finally:
            fib_coletor.HX711_SCALE_RATIO = escala_anterior
            fib_coletor._hx_modo_raw = False

        gpio_mock = MagicMock()
        gpio_mock.input.side_effect = [1, 0, RuntimeError("GPIO falhou")]
        fib_coletor.GPIO = gpio_mock
        fib_coletor.SENSOR_PIR_OK = True
        fib_coletor._gpio_ativo = True
        self.assertEqual(fib_coletor.ler_presenca(), 1)
        self.assertEqual(fib_coletor.ler_presenca(), 0)
        self.assertEqual(fib_coletor.ler_presenca(), 0)

        fib_coletor.limpar_gpio()
        gpio_mock.cleanup.assert_called_once()

    def test_concorrencia_sqlite_coletor_e_painel(self):
        fib_coletor.inicializar_banco(self.db_path)
        fib_app.app.config["DB_PATH"] = self.db_path
        fib_app._bancos_inicializados.clear()
        erros = []

        def escritor():
            try:
                for i in range(60):
                    fib_coletor.gravar_leitura("Granito", 20.0 + i, 50.0, i % 2, db_path=self.db_path)
            except Exception as exc:
                erros.append(exc)

        def leitor():
            try:
                for _ in range(30):
                    dados = fib_app.obter_dados_painel(db_path=self.db_path)
                    self.assertGreaterEqual(dados["total_leituras"], 0)
            except Exception as exc:
                erros.append(exc)

        t1 = threading.Thread(target=escritor)
        t2 = threading.Thread(target=leitor)
        t3 = threading.Thread(target=leitor)
        t1.start()
        t2.start()
        t3.start()
        t1.join()
        t2.join()
        t3.join()

        self.assertEqual(erros, [])
        dados_finais = fib_app.obter_dados_painel(db_path=self.db_path)
        self.assertEqual(dados_finais["total_leituras"], 60)

    def test_subprocesso_coletor_e_sigterm_limpo(self):
        env = os.environ.copy()
        env["FIBROTECH_DB"] = self.db_path
        env["FIBROTECH_MATERIAL"] = "TesteSubprocesso"
        env["FIBROTECH_INTERVALO"] = "0.25"
        env["FIBROTECH_SIMULACAO"] = "1"

        proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJETO_DIR, "coletor.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            import time

            deadline = time.monotonic() + 5.0
            total = 0
            while time.monotonic() < deadline:
                if os.path.exists(self.db_path):
                    try:
                        with closing(sqlite3.connect(self.db_path)) as conn:
                            total = conn.execute(
                                "SELECT COUNT(*) FROM leituras WHERE material = ?",
                                ("TesteSubprocesso",),
                            ).fetchone()[0]
                        if total >= 2:
                            break
                    except sqlite3.Error:
                        pass
                time.sleep(0.15)
            proc.send_signal(signal.SIGTERM)
            saida, _ = proc.communicate(timeout=5)
        except Exception:
            proc.kill()
            raise

        self.assertEqual(proc.returncode, 0, msg=saida)
        self.assertIn("Coletor finalizado.", saida)
        self.assertGreaterEqual(total, 2, msg=saida)


class TestDashboardEBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "teste_app.db")
        fib_app.app.config["DB_PATH"] = self.db_path
        fib_app._bancos_inicializados.clear()
        fib_app.inicializar_banco(self.db_path)
        self.client = fib_app.app.test_client()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _inserir_lote(self, n, material="Granito", timestamp_fixo=None):
        with closing(sqlite3.connect(self.db_path)) as conn:
            for i in range(n):
                ts = timestamp_fixo or f"2026-12-09 10:{i // 60:02d}:{i % 60:02d}"
                conn.execute(
                    """
                    INSERT INTO leituras (timestamp, material, peso, frequencia_hz, presenca, rpm)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ts, material, 10.0 + i, 40.0 + (i % 20), 1 if i % 2 == 0 else 0, 1200 if i == n - 1 else 0),
                )
            conn.commit()

    def test_banco_vazio_nao_quebra(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Nenhuma leitura encontrada", html)

        api = self.client.get("/api/dados")
        self.assertEqual(api.status_code, 200)
        payload = api.json
        self.assertEqual(payload["total_leituras"], 0)
        self.assertEqual(payload["fan_rpm"], 0)
        self.assertFalse(payload["coletor_ativo"])

        csv_resp = self.client.get("/exportar")
        self.assertEqual(csv_resp.status_code, 200)
        texto_csv = csv_resp.get_data(as_text=True)
        self.assertTrue(texto_csv.startswith("\ufeffID,Timestamp,Material"))

    def test_copia_do_banco_real_leituras_db(self):
        banco_real = os.path.join(PROJETO_DIR, "leituras.db")
        if not os.path.exists(banco_real):
            self.skipTest("leituras.db real não encontrado")
        copia_db = os.path.join(self.tmpdir.name, "copia_real.db")
        shutil.copy2(banco_real, copia_db)
        fib_app.app.config["DB_PATH"] = copia_db
        fib_app._bancos_inicializados.clear()

        with closing(sqlite3.connect(copia_db)) as conn:
            total_granito = conn.execute(
                "SELECT COUNT(*) FROM leituras WHERE material = 'Granito'"
            ).fetchone()[0]

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        soup = BeautifulSoup(html, "html.parser")
        self.assertIn("Granito", html)
        self.assertNotIn("fan-svg--spin", soup.select_one("#fan-icon").get("class", []))
        self.assertIsNotNone(soup.select_one("#status-dot"))
        self.assertEqual(len(soup.select("#leituras-tbody tr")), min(10, total_granito))
        self.assertNotIn("https://", html)  # Painel 100% offline, sem CDNs externos

        csv_resp = self.client.get("/exportar?material=Granito")
        self.assertEqual(csv_resp.status_code, 200)
        linhas = csv_resp.get_data(as_text=True).lstrip("\ufeff").splitlines()
        self.assertEqual(len(linhas), 1 + total_granito)

    def test_paginacao_ordem_decrescente_e_limites(self):
        self._inserir_lote(35, material="Mármore")
        p1 = self.client.get("/api/dados?material=M%C3%A1rmore&pagina=1") if USANDO_FLASK_REAL else self.client.get("/api/dados", query_string={"material": "Mármore", "pagina": "1"})
        dados_p1 = p1.json
        self.assertEqual(dados_p1["total_leituras"], 35)
        self.assertEqual(dados_p1["total_paginas"], 4)
        self.assertEqual(len(dados_p1["leituras"]), 10)
        # Mais recente primeiro (peso = 10 + 34 = 44.0)
        self.assertEqual(dados_p1["leituras"][0]["peso"], 44.0)
        self.assertEqual(dados_p1["peso_atual"], 44.0)
        self.assertEqual(dados_p1["fan_rpm"], 1200)

        for param_invalido in ("abc", "-5", "0", "9999"):
            resp = self.client.get("/api/dados", query_string={"pagina": param_invalido})
            self.assertEqual(resp.status_code, 200)
            self.assertGreaterEqual(resp.json["pagina"], 1)
            self.assertLessEqual(resp.json["pagina"], 4)

        visiveis = fib_app.calcular_paginas_visiveis(50, 100)
        self.assertEqual(visiveis, [1, None, 48, 49, 50, 51, 52, None, 100])

    def test_linhas_com_null_xss_e_csv_injection(self):
        agora_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO leituras (timestamp, material, peso, frequencia_hz, presenca, rpm) VALUES (?, ?, ?, ?, ?, ?)",
                (agora_ts, "<script>alert(1)</script>", None, None, None, None),
            )
            conn.execute(
                "INSERT INTO leituras (timestamp, material, peso, frequencia_hz, presenca, rpm) VALUES (?, ?, ?, ?, ?, ?)",
                (agora_ts, "=CMD|'/C calc'!A0", 55.2, 33.1, 1, 1500),
            )
            conn.commit()

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        soup = BeautifulSoup(html, "html.parser")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("Coletando · ao vivo", html)
        self.assertIn("fan-svg--spin", soup.select_one("#fan-icon").get("class", []))
        self.assertIn("status-dot--live", soup.select_one("#status-dot").get("class", []))
        self.assertNotIn("status-dot--idle", soup.select_one("#status-dot").get("class", []))

        csv_resp = self.client.get("/exportar")
        linhas_csv = list(csv.reader(io.StringIO(csv_resp.get_data(as_text=True).lstrip("\ufeff"))))
        materiais_csv = [linha[2] for linha in linhas_csv[1:]]
        self.assertIn("'=CMD|'/C calc'!A0", materiais_csv)

    def test_stress_10000_leituras(self):
        self._inserir_lote(10000, material="Quartzo")
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("10000", html)

        api = self.client.get("/api/dados")
        dados = api.json
        self.assertEqual(len(dados["leituras"]), 10)
        self.assertEqual(len(dados["datas"]), 120)
        self.assertEqual(len(dados["pesos"]), 120)

        csv_resp = self.client.get("/exportar")
        linhas = csv_resp.get_data(as_text=True).lstrip("\ufeff").splitlines()
        self.assertEqual(len(linhas), 10001)

    def test_health_endpoint_e_arquivos_estaticos(self):
        health_ok = self.client.get("/health")
        self.assertEqual(health_ok.status_code, 200)
        self.assertEqual(health_ok.json["status"], "ok")

        # Banco inválido (apontando para um diretório) deve responder 503 sem derrubar o servidor
        fib_app.app.config["DB_PATH"] = self.tmpdir.name
        fib_app._bancos_inicializados.clear()
        health_err = self.client.get("/health")
        self.assertEqual(health_err.status_code, 503)
        self.assertEqual(health_err.json["status"], "erro")

        with open(os.path.join(PROJETO_DIR, "static", "css", "style.css"), encoding="utf-8") as f:
            css = f.read()
        self.assertIn("overflow-x: auto;", css)
        self.assertNotIn("overflow: hidden;\n    border-radius: 16px;", css)


if __name__ == "__main__":
    print(f"Executando testes Fibrotech (USANDO_FLASK_REAL={USANDO_FLASK_REAL})...")
    unittest.main(verbosity=2)
