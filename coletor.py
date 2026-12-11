import logging
import math
import os
import signal
import sqlite3
import sys
import time
from contextlib import closing

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("FIBROTECH_DB", os.path.join(BASE_DIR, "leituras.db"))
MATERIAL_ATUAL = os.environ.get("FIBROTECH_MATERIAL", "Granito").strip() or "Granito"

try:
    INTERVALO_SEGUNDOS = max(0.2, float(os.environ.get("FIBROTECH_INTERVALO", "1.0")))
except ValueError:
    INTERVALO_SEGUNDOS = 1.0

MPU_ENDERECO = int(os.environ.get("FIBROTECH_MPU_ADDR", "0x68"), 0)
MPU_AMOSTRAS = max(8, int(os.environ.get("FIBROTECH_MPU_AMOSTRAS", "32")))
MPU_INTERVALO_AMOSTRA = max(0.002, float(os.environ.get("FIBROTECH_MPU_DT", "0.01")))
MPU_LIMIAR_RMS = 0.15

HX711_DOUT_PIN = int(os.environ.get("FIBROTECH_HX711_DOUT", "5"))
HX711_SCK_PIN = int(os.environ.get("FIBROTECH_HX711_SCK", "6"))
HX711_SCALE_RATIO = float(os.environ.get("FIBROTECH_HX711_SCALE", "1.0"))

PINO_PIR = int(os.environ.get("FIBROTECH_PIR_PIN", "17"))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("fibrotech.coletor")

SENSOR_MPU_OK = False
SENSOR_HX711_OK = False
SENSOR_PIR_OK = False
sensor_mpu = None
hx = None
GPIO = None
_gpio_ativo = False
_hx_modo_raw = False
_hx_tara_raw = 0.0


def conectar(db_path=DB_PATH):
    conn = sqlite3.connect(db_path, timeout=10)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def inicializar_banco(db_path=DB_PATH):
    pasta = os.path.dirname(os.path.abspath(db_path))
    if pasta:
        os.makedirs(pasta, exist_ok=True)
    with closing(conectar(db_path)) as conn:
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


def inicializar_sensores():
    global SENSOR_MPU_OK, SENSOR_HX711_OK, SENSOR_PIR_OK
    global sensor_mpu, hx, GPIO, _gpio_ativo, _hx_modo_raw, _hx_tara_raw

    SENSOR_MPU_OK = False
    SENSOR_HX711_OK = False
    SENSOR_PIR_OK = False
    sensor_mpu = None
    hx = None
    GPIO = None
    _gpio_ativo = False
    _hx_modo_raw = False
    _hx_tara_raw = 0.0

    if os.environ.get("FIBROTECH_SIMULACAO", "0") == "1":
        logger.info("Modo simulação forçado via FIBROTECH_SIMULACAO=1.")
        return

    # MPU6050 (acelerômetro -> frequência de vibração)
    try:
        from mpu6050 import mpu6050

        sensor_mpu = mpu6050(MPU_ENDERECO)
        SENSOR_MPU_OK = True
        logger.info("MPU6050 iniciado no endereço 0x%02X.", MPU_ENDERECO)
    except ImportError:
        logger.warning("Biblioteca mpu6050 não encontrada. Frequência em modo simulação.")
    except Exception as exc:
        logger.warning("Erro ao iniciar MPU6050 (%s). Frequência em modo simulação.", exc)

    # RPi.GPIO (usado por HC-SR501 e eventualmente HX711)
    try:
        import RPi.GPIO as _gpio

        GPIO = _gpio
        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BCM)
    except ImportError:
        GPIO = None
        logger.warning("RPi.GPIO não encontrada. Presença em modo simulação.")
    except Exception as exc:
        GPIO = None
        logger.warning("RPi.GPIO indisponível (%s). Presença em modo simulação.", exc)

    # Célula de carga + HX711 (peso)
    try:
        from hx711 import HX711

        hx = HX711(dout_pin=HX711_DOUT_PIN, pd_sck_pin=HX711_SCK_PIN)
        if hasattr(hx, "zero") and hasattr(hx, "get_weight_mean"):
            if hasattr(hx, "set_scale_ratio"):
                hx.set_scale_ratio(HX711_SCALE_RATIO)
            hx.zero()
            _hx_modo_raw = False
        elif hasattr(hx, "get_raw_data"):
            if hasattr(hx, "reset"):
                hx.reset()
            vezes_tara = max(3, int(getattr(hx, "min_measures", 3)))
            tara = hx.get_raw_data(times=vezes_tara)
            if tara is None or isinstance(tara, bool) or not math.isfinite(float(tara)):
                raise RuntimeError(f"leitura inicial de tara inválida ({tara!r})")
            _hx_tara_raw = float(tara)
            _hx_modo_raw = True
        else:
            raise RuntimeError("API da biblioteca hx711 incompatível")

        SENSOR_HX711_OK = True
        _gpio_ativo = True
        if HX711_SCALE_RATIO == 1.0:
            logger.warning(
                "HX711 iniciado (pinos DOUT=%d, SCK=%d) com escala padrão 1.0; "
                "defina FIBROTECH_HX711_SCALE após calibrar com peso conhecido.",
                HX711_DOUT_PIN,
                HX711_SCK_PIN,
            )
        else:
            logger.info(
                "HX711 iniciado (pinos DOUT=%d, SCK=%d, escala=%.4f).",
                HX711_DOUT_PIN,
                HX711_SCK_PIN,
                HX711_SCALE_RATIO,
            )
    except ImportError:
        logger.warning("Biblioteca hx711 não encontrada. Peso em modo simulação.")
    except Exception as exc:
        logger.warning("Erro ao iniciar HX711 (%s). Peso em modo simulação.", exc)

    # Sensor de presença HC-SR501 (PIR)
    if GPIO is not None:
        try:
            GPIO.setup(PINO_PIR, GPIO.IN)
            SENSOR_PIR_OK = True
            _gpio_ativo = True
            logger.info("HC-SR501 iniciado no pino BCM %d.", PINO_PIR)
        except Exception as exc:
            logger.warning("Erro ao configurar HC-SR501 (%s). Presença em modo simulação.", exc)


def estimar_frequencia_hz(amostras_xyz, taxa_amostragem_hz, limiar_rms=MPU_LIMIAR_RMS):
    """Estima a frequência dominante (Hz) removendo gravidade (DC) via DFT com janela Hann."""
    n = len(amostras_xyz)
    if n < 4 or taxa_amostragem_hz <= 0:
        return 0.0

    mx = sum(a[0] for a in amostras_xyz) / n
    my = sum(a[1] for a in amostras_xyz) / n
    mz = sum(a[2] for a in amostras_xyz) / n

    dx = [a[0] - mx for a in amostras_xyz]
    dy = [a[1] - my for a in amostras_xyz]
    dz = [a[2] - mz for a in amostras_xyz]

    ener_x = sum(v * v for v in dx)
    ener_y = sum(v * v for v in dy)
    ener_z = sum(v * v for v in dz)

    rms_total = math.sqrt((ener_x + ener_y + ener_z) / n)
    if rms_total < limiar_rms:
        return 0.0

    if ener_x >= ener_y and ener_x >= ener_z:
        sinal = dx
    elif ener_y >= ener_z:
        sinal = dy
    else:
        sinal = dz

    janela = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n - 1))) for i in range(n)]
    sinal_win = [sinal[i] * janela[i] for i in range(n)]

    max_k = n // 2
    if max_k < 1:
        return 0.0

    magnitudes = [0.0] * (max_k + 1)
    for k in range(1, max_k + 1):
        passo = 2.0 * math.pi * k / n
        re = sum(sinal_win[i] * math.cos(passo * i) for i in range(n))
        im = -sum(sinal_win[i] * math.sin(passo * i) for i in range(n))
        magnitudes[k] = math.hypot(re, im)

    k_pico = max(range(1, max_k + 1), key=lambda k: magnitudes[k])
    if magnitudes[k_pico] <= 0.0:
        return 0.0

    delta = 0.0
    if 1 < k_pico < max_k:
        m_esq, m_centro, m_dir = magnitudes[k_pico - 1], magnitudes[k_pico], magnitudes[k_pico + 1]
        denom = m_esq - 2.0 * m_centro + m_dir
        if denom < 0.0:
            delta = max(-0.5, min(0.5, 0.5 * (m_esq - m_dir) / denom))

    freq_hz = (k_pico + delta) * taxa_amostragem_hz / n
    return round(max(0.0, freq_hz), 2)


def ler_hz():
    if SENSOR_MPU_OK and sensor_mpu is not None:
        try:
            amostras = []
            t_inicio = time.perf_counter()
            for idx in range(MPU_AMOSTRAS):
                acc = sensor_mpu.get_accel_data()
                amostras.append((float(acc["x"]), float(acc["y"]), float(acc["z"])))
                if idx < MPU_AMOSTRAS - 1:
                    time.sleep(MPU_INTERVALO_AMOSTRA)
            dt_total = time.perf_counter() - t_inicio
            if dt_total <= 0 or len(amostras) < 4:
                return 0.0
            taxa_real = (len(amostras) - 1) / dt_total
            return estimar_frequencia_hz(amostras, taxa_real)
        except Exception as exc:
            logger.warning("Falha ao ler MPU6050: %s", exc)
            return 0.0

    hz = 50.0 + 10.0 * math.sin(time.time())
    return round(hz, 2)


def ler_peso():
    if SENSOR_HX711_OK and hx is not None:
        try:
            if _hx_modo_raw:
                valor = hx.get_raw_data(times=5)
                if valor is None or isinstance(valor, bool):
                    logger.warning("Leitura inválida do HX711 (%r).", valor)
                    return 0.0
                escala = HX711_SCALE_RATIO if HX711_SCALE_RATIO != 0 else 1.0
                peso = (float(valor) - _hx_tara_raw) / escala
            else:
                valor = hx.get_weight_mean(readings=5)
                if valor is None or isinstance(valor, bool):
                    logger.warning("Leitura inválida do HX711 (%r).", valor)
                    return 0.0
                peso = float(valor)

            if not math.isfinite(peso):
                return 0.0
            return round(max(peso, 0.0), 2)
        except Exception as exc:
            logger.warning("Falha ao ler HX711: %s", exc)
            return 0.0

    peso = 25.0 + 15.0 * math.sin(time.time() / 3.0)
    return round(max(peso, 0.0), 2)


def ler_presenca():
    if SENSOR_PIR_OK and GPIO is not None:
        try:
            return 1 if GPIO.input(PINO_PIR) else 0
        except Exception as exc:
            logger.warning("Falha ao ler HC-SR501: %s", exc)
            return 0

    return 1 if math.sin(time.time() / 5.0) > 0 else 0


def _sanitizar_float(valor, padrao=0.0):
    try:
        num = float(valor)
    except (TypeError, ValueError):
        return padrao
    return num if math.isfinite(num) else padrao


def gravar_leitura(material, peso, freq_hz, presenca, rpm=0, db_path=DB_PATH):
    material_limpo = str(material or MATERIAL_ATUAL).strip() or MATERIAL_ATUAL
    peso_val = round(max(_sanitizar_float(peso), 0.0), 2)
    freq_val = round(max(_sanitizar_float(freq_hz), 0.0), 2)
    presenca_val = 1 if int(bool(presenca)) else 0
    try:
        rpm_val = max(0, int(rpm))
    except (TypeError, ValueError):
        rpm_val = 0

    with closing(conectar(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO leituras (timestamp, material, peso, frequencia_hz, presenca, rpm)
            VALUES (datetime('now', 'localtime'), ?, ?, ?, ?, ?)
            """,
            (material_limpo, peso_val, freq_val, presenca_val, rpm_val),
        )
        conn.commit()


def limpar_gpio():
    if _gpio_ativo and GPIO is not None:
        try:
            GPIO.cleanup()
        except Exception as exc:
            logger.debug("Erro ao limpar GPIO: %s", exc)


def main():
    executando = True

    def _parar(signum, _frame):
        nonlocal executando
        logger.info("Sinal %d recebido. Encerrando coletor...", signum)
        executando = False

    signal.signal(signal.SIGTERM, _parar)
    signal.signal(signal.SIGINT, _parar)

    inicializar_banco(DB_PATH)
    inicializar_sensores()

    logger.info(
        "Coletor iniciado | banco=%s | material=%s | intervalo=%.2fs",
        DB_PATH,
        MATERIAL_ATUAL,
        INTERVALO_SEGUNDOS,
    )

    proximo_ciclo = time.monotonic()
    try:
        while executando:
            hz = ler_hz()
            peso = ler_peso()
            presenca = ler_presenca()

            try:
                # Sem sensor de tacômetro hardware conectado no momento; rpm permanece 0.
                gravar_leitura(MATERIAL_ATUAL, peso, hz, presenca, rpm=0, db_path=DB_PATH)
                logger.info(
                    "[%s] Peso: %.2fg | Frequência: %.2fHz | Presença: %d",
                    MATERIAL_ATUAL,
                    peso,
                    hz,
                    presenca,
                )
            except sqlite3.Error as exc:
                logger.error("Erro ao gravar leitura: %s", exc)

            proximo_ciclo += INTERVALO_SEGUNDOS
            atraso = proximo_ciclo - time.monotonic()
            if atraso > 0:
                time.sleep(atraso)
            else:
                proximo_ciclo = time.monotonic()
    finally:
        limpar_gpio()
        logger.info("Coletor finalizado.")


if __name__ == "__main__":
    main()
