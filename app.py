import csv
import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from io import StringIO

from flask import Flask, Response, jsonify, render_template, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("FIBROTECH_DB", os.path.join(BASE_DIR, "leituras.db"))
POR_PAGINA_PADRAO = 10
LIMITE_GRAFICO_PADRAO = 120
COLETOR_TIMEOUT_SEGUNDOS = 8

app = Flask(__name__)
app.config["DB_PATH"] = DB_PATH

_bancos_inicializados = set()


def obter_db_path():
    return app.config.get("DB_PATH", DB_PATH)


def conectar(db_path=None):
    caminho = db_path or obter_db_path()
    conn = sqlite3.connect(caminho, timeout=10)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def inicializar_banco(db_path=None):
    caminho = db_path or obter_db_path()
    pasta = os.path.dirname(os.path.abspath(caminho))
    if pasta:
        os.makedirs(pasta, exist_ok=True)
    with closing(conectar(caminho)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leituras (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                material TEXT,
                peso REAL,
                frequencia_hz REAL,
                presenca INTEGER,
                rpm INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_leituras_ts ON leituras (timestamp)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_leituras_material_ts ON leituras (material, timestamp)"
        )
        conn.commit()
    _bancos_inicializados.add(caminho)


def garantir_banco(db_path=None):
    caminho = db_path or obter_db_path()
    if caminho not in _bancos_inicializados or not os.path.exists(caminho):
        inicializar_banco(caminho)


def _float_seguro(valor, padrao=0.0):
    try:
        num = float(valor)
    except (TypeError, ValueError):
        return padrao
    return num if math.isfinite(num) else padrao


def _int_seguro(valor, padrao=0):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return padrao


def _parse_int_positivo(valor, padrao=1):
    try:
        num = int(valor)
        return num if num >= 1 else padrao
    except (TypeError, ValueError):
        return padrao


def _coletor_esta_ativo(ultimo_ts_global):
    if not ultimo_ts_global:
        return False
    try:
        dt = datetime.strptime(str(ultimo_ts_global), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    delta = (datetime.now() - dt).total_seconds()
    return -2.0 <= delta <= COLETOR_TIMEOUT_SEGUNDOS


def calcular_paginas_visiveis(pagina_atual, total_paginas, janela=2):
    if total_paginas <= 7:
        return list(range(1, total_paginas + 1))
    paginas = {1, total_paginas}
    inicio = max(1, pagina_atual - janela)
    fim = min(total_paginas, pagina_atual + janela)
    for p in range(inicio, fim + 1):
        paginas.add(p)
    resultado = []
    anterior = None
    for p in sorted(paginas):
        if anterior is not None and p - anterior > 1:
            resultado.append(None)
        resultado.append(p)
        anterior = p
    return resultado


def _normalizar_linha(row):
    return {
        "id": _int_seguro(row[0]),
        "timestamp": row[1] or "",
        "material": row[2] or "",
        "peso": round(_float_seguro(row[3]), 2),
        "frequencia_hz": round(_float_seguro(row[4]), 2),
        "presenca": 1 if _int_seguro(row[5]) == 1 else 0,
        "rpm": max(0, _int_seguro(row[6])),
    }


def obter_dados_painel(
    material="",
    pagina=1,
    por_pagina=POR_PAGINA_PADRAO,
    limite_grafico=LIMITE_GRAFICO_PADRAO,
    db_path=None,
):
    caminho = db_path or obter_db_path()
    garantir_banco(caminho)

    material = (material or "").strip()
    pagina = max(1, _parse_int_positivo(pagina, 1))
    por_pagina = max(1, min(100, _parse_int_positivo(por_pagina, POR_PAGINA_PADRAO)))
    limite_grafico = max(10, min(500, _parse_int_positivo(limite_grafico, LIMITE_GRAFICO_PADRAO)))

    where_sql = "WHERE material = ?" if material else ""
    params = (material,) if material else ()

    with closing(conectar(caminho)) as conn:
        cur = conn.cursor()

        materiais = [
            row[0]
            for row in cur.execute(
                """
                SELECT DISTINCT material
                FROM leituras
                WHERE material IS NOT NULL AND TRIM(material) != ''
                ORDER BY material
                """
            ).fetchall()
        ]

        resumo = cur.execute(
            f"""
            SELECT
                COUNT(*),
                COALESCE(AVG(peso), 0.0),
                COALESCE(AVG(frequencia_hz), 0.0),
                COALESCE(AVG(CASE WHEN presenca = 1 THEN 100.0 ELSE 0.0 END), 0.0)
            FROM leituras
            {where_sql}
            """,
            params,
        ).fetchone()

        total_leituras = _int_seguro(resumo[0])
        avg_peso = round(_float_seguro(resumo[1]), 2)
        avg_freqhz = round(_float_seguro(resumo[2]), 2)
        presenca_pct = round(_float_seguro(resumo[3]), 1)

        total_paginas = max(1, math.ceil(total_leituras / por_pagina))
        pagina = min(pagina, total_paginas)
        offset = (pagina - 1) * por_pagina

        ultima_row = cur.execute(
            f"""
            SELECT id, timestamp, material, peso, frequencia_hz, presenca, rpm
            FROM leituras
            {where_sql}
            ORDER BY timestamp DESC, id DESC
            LIMIT 1
            """,
            params,
        ).fetchone()

        ultima_global = cur.execute(
            "SELECT timestamp FROM leituras ORDER BY timestamp DESC, id DESC LIMIT 1"
        ).fetchone()

        rows_pagina = cur.execute(
            f"""
            SELECT id, timestamp, material, peso, frequencia_hz, presenca, rpm
            FROM leituras
            {where_sql}
            ORDER BY timestamp DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            params + (por_pagina, offset),
        ).fetchall()

        rows_grafico = cur.execute(
            f"""
            SELECT timestamp, peso, frequencia_hz
            FROM leituras
            {where_sql}
            ORDER BY timestamp DESC, id DESC
            LIMIT ?
            """,
            params + (limite_grafico,),
        ).fetchall()

    rows_grafico.reverse()

    leituras = [_normalizar_linha(r) for r in rows_pagina]
    ultima = _normalizar_linha(ultima_row) if ultima_row else None
    fan_rpm = ultima["rpm"] if ultima else 0
    peso_atual = ultima["peso"] if ultima else 0.0
    freq_atual = ultima["frequencia_hz"] if ultima else 0.0
    presenca_atual = ultima["presenca"] if ultima else 0
    material_atual = ultima["material"] if ultima else ""
    ultimo_timestamp = ultima["timestamp"] if ultima else None
    coletor_ativo = _coletor_esta_ativo(ultima_global[0] if ultima_global else None)

    return {
        "materiais": materiais,
        "material": material,
        "leituras": leituras,
        "datas": [r[0] or "" for r in rows_grafico],
        "pesos": [round(_float_seguro(r[1]), 2) for r in rows_grafico],
        "freqhz": [round(_float_seguro(r[2]), 2) for r in rows_grafico],
        "total_leituras": total_leituras,
        "avg_peso": avg_peso,
        "avg_freqhz": avg_freqhz,
        "presenca_pct": presenca_pct,
        "peso_atual": peso_atual,
        "freq_atual": freq_atual,
        "presenca_atual": presenca_atual,
        "material_atual": material_atual,
        "fan_rpm": fan_rpm,
        "ultimo_timestamp": ultimo_timestamp,
        "coletor_ativo": coletor_ativo,
        "pagina": pagina,
        "total_paginas": total_paginas,
        "por_pagina": por_pagina,
        "paginas_visiveis": calcular_paginas_visiveis(pagina, total_paginas),
    }


def _celula_csv_segura(valor):
    if isinstance(valor, str) and valor.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + valor
    return valor


@app.route("/")
def index():
    material = request.args.get("material", "").strip()
    pagina = _parse_int_positivo(request.args.get("pagina"), 1)
    dados = obter_dados_painel(material=material, pagina=pagina)
    return render_template("index.html", **dados)


@app.route("/api/dados")
def api_dados():
    material = request.args.get("material", "").strip()
    pagina = _parse_int_positivo(request.args.get("pagina"), 1)
    dados = obter_dados_painel(material=material, pagina=pagina)
    return jsonify(dados)


@app.route("/exportar")
def exportar():
    material = request.args.get("material", "").strip()
    caminho = obter_db_path()
    garantir_banco(caminho)

    where_sql = "WHERE material = ?" if material else ""
    params = (material,) if material else ()

    def gerar_csv():
        buffer = StringIO()
        writer = csv.writer(buffer)
        yield "\ufeff"
        writer.writerow(["ID", "Timestamp", "Material", "Peso", "Frequência_Hz", "Presença", "RPM"])
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)

        with closing(conectar(caminho)) as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                SELECT id, timestamp, material, peso, frequencia_hz, presenca, rpm
                FROM leituras
                {where_sql}
                ORDER BY timestamp DESC, id DESC
                """,
                params,
            )
            while True:
                lote = cur.fetchmany(500)
                if not lote:
                    break
                for row in lote:
                    writer.writerow([
                        _int_seguro(row[0]),
                        row[1] or "",
                        _celula_csv_segura(row[2] or ""),
                        round(_float_seguro(row[3]), 2),
                        round(_float_seguro(row[4]), 2),
                        1 if _int_seguro(row[5]) == 1 else 0,
                        max(0, _int_seguro(row[6])),
                    ])
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)

    return Response(
        gerar_csv(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="leituras.csv"'},
    )


@app.route("/health")
def health():
    caminho = obter_db_path()
    try:
        garantir_banco(caminho)
        with closing(conectar(caminho)) as conn:
            row = conn.execute("SELECT COUNT(*), MAX(timestamp) FROM leituras").fetchone()
        return jsonify({
            "status": "ok",
            "total_leituras": _int_seguro(row[0]),
            "ultimo_timestamp": row[1],
        }), 200
    except sqlite3.Error as exc:
        return jsonify({"status": "erro", "detalhe": str(exc)}), 503


if __name__ == "__main__":
    inicializar_banco(obter_db_path())
    host = os.environ.get("FIBROTECH_HOST", "0.0.0.0")
    port = _parse_int_positivo(os.environ.get("FIBROTECH_PORT"), 5000)
    debug = os.environ.get("FIBROTECH_DEBUG", "0") == "1"
    app.run(host=host, port=port, debug=debug, threaded=True)
