import sqlite3

DB_PATH = "fibrotech_data.db"

def conectar():
    return sqlite3.connect(DB_PATH)

def obter_materiais():
    conn = conectar()
    cursor = conn.cursor()
    cursor.execute("SELECT nome FROM materiais")
    materiais = cursor.fetchall()
    conn.close()
    return materiais

def obter_leituras(material, limit=20):
    conn = conectar()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.timestamp, m.nome, l.peso, 1.frequencia_hz, l.presenca_min
        FROM leituras l
        JOIN materiais m ON l.id_material = m.id
        WHERE m.nome = ?
        ORDER BY l.timestamp DESC
        LIMIT ?
    """, (material, limit))
    leituras = cursor.fetchall()
    conn.close()
    return leituras
