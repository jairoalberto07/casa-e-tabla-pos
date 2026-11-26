import hashlib
import os
import secrets
import sqlite3
from datetime import datetime
from typing import Optional

DB_PATH = "casa_e_tabla.db"

CATALOGO_BASE_EXCEL = [
    ("Costeñitas", "Cervezas", 216, 1760, 3000),
    ("Aguila Light", "Cervezas", 18, 2283, 3500),
    ("Aguila", "Cervezas", 210, 2216, 3500),
    ("Club Colombia", "Cervezas", 13, 2893, 4000),
    ("Cerveza Corona Cero", "Cervezas", 19, 3541, 4000),
    ("Cerveza Coronita", "Cervezas", 17, 2941, 4000),
    ("Cerveza Stella", "Cervezas", 10, 3729, 5000),
    ("Gatorade", "Hidratantes", 0, 3600, 6000),
    ("Electrolit", "Hidratantes", 3, 6600, 9000),
    ("Tetra Medellín 3 Años", "Licores", 4, 67000, 85000),
    ("Tetra Aguardiente", "Licores", 5, 60000, 80000),
    ("Botella Medellín 5 Años", "Licores", 1, 68000, 90000),
    ("Botella Medellín 8 Años", "Licores", 3, 80000, 90000),
    ("Garrafón Medellín 3 Años", "Licores", 1, 101990, 150000),
    ("Garrafón Aguardiente", "Licores", 1, 106890, 150000),
    ("Botella Caldas Tradicional", "Licores", 1, 49000, 70000),
    ("Botella Caldas Esencia", "Licores", 1, 42000, 70000),
    ("Botella Aguardiente Amarillo", "Licores", 1, 60000, 80000),
    ("Botella Aguardiente Pequeña", "Licores", 1, 25000, 35000),
    ("Botella de Agua", "Bebidas", 24, 1500, 3000),
    ("Botella de Agua con Gas", "Bebidas", 0, 1250, 3000),
    ("Gaseosa Coca-Cola", "Bebidas", 3, 3000, 5000),
    ("Soda", "Bebidas", 6, 2150, 3000),
    ("Pony Malta", "Bebidas", 0, 2317, 3000),
    ("Paquete de Mecato", "Snacks", 0, 750, 2000),
    ("Paquete de Mecato Rizada", "Snacks", 7, 1850, 4000),
    ("Alka Seltzer", "Otros", 7, 690, 2000),
]

def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

def hash_password(password: str, salt: Optional[str] = None) -> str:
    if not salt:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"

def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
        return secrets.compare_digest(hash_password(password, salt), stored)
    except Exception:
        return False

def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.executescript("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT NOT NULL,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            rol TEXT NOT NULL CHECK (rol IN ('admin', 'vendedor')),
            creado_en TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS productos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT UNIQUE NOT NULL,
            categoria TEXT NOT NULL DEFAULT 'General',
            stock_actual INTEGER NOT NULL DEFAULT 0,
            costo_unitario REAL NOT NULL,
            precio_venta REAL NOT NULL,
            activo INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS cierres_semanales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            etiqueta TEXT NOT NULL,
            ventas_totales REAL NOT NULL DEFAULT 0,
            utilidad_total REAL NOT NULL DEFAULT 0,
            recaudado_total REAL NOT NULL DEFAULT 0,
            cartera_pendiente REAL NOT NULL DEFAULT 0,
            total_cuentas INTEGER NOT NULL DEFAULT 0,
            cerrado_por TEXT NOT NULL,
            cerrado_en TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS cuentas_cliente (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cliente TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'ABIERTA' CHECK (estado IN ('ABIERTA', 'PAGADA')),
            total_venta REAL NOT NULL DEFAULT 0,
            total_costo REAL NOT NULL DEFAULT 0,
            total_utilidad REAL NOT NULL DEFAULT 0,
            total_pagado REAL NOT NULL DEFAULT 0,
            vendedor_nombre TEXT NOT NULL,
            cierre_id INTEGER,
            creado_en TEXT NOT NULL,
            actualizado_en TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS items_cuenta (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cuenta_id INTEGER NOT NULL,
            producto_id INTEGER NOT NULL,
            producto_nombre TEXT NOT NULL,
            cantidad INTEGER NOT NULL,
            costo_unitario REAL NOT NULL,
            precio_unitario REAL NOT NULL,
            subtotal REAL NOT NULL,
            utilidad REAL NOT NULL,
            agregado_por TEXT NOT NULL,
            creado_en TEXT NOT NULL,
            FOREIGN KEY (cuenta_id) REFERENCES cuentas_cliente(id) ON DELETE CASCADE,
            FOREIGN KEY (producto_id) REFERENCES productos(id)
        );

        CREATE TABLE IF NOT EXISTS abonos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cuenta_id INTEGER NOT NULL,
            monto REAL NOT NULL,
            metodo_pago TEXT NOT NULL DEFAULT 'Efectivo',
            registrado_por TEXT NOT NULL,
            creado_en TEXT NOT NULL,
            FOREIGN KEY (cuenta_id) REFERENCES cuentas_cliente(id) ON DELETE CASCADE
        );
    """)

    # Migración segura si ya existía cuentas_cliente sin cierre_id
    cols = [row["name"] for row in cur.execute("PRAGMA table_info(cuentas_cliente)").fetchall()]
    if "cierre_id" not in cols:
        cur.execute("ALTER TABLE cuentas_cliente ADD COLUMN cierre_id INTEGER")

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cur.execute("SELECT id FROM usuarios WHERE username = 'admin'")
    if not cur.fetchone():
        cur.execute(
            "INSERT INTO usuarios (nombre, username, password_hash, rol, creado_en) VALUES (?, ?, ?, ?, ?)",
            ("Administrador Casa e' Tabla", "admin", hash_password("admin123"), "admin", ahora)
        )

    cur.execute("SELECT COUNT(*) AS c FROM productos")
    if cur.fetchone()["c"] == 0:
        cargados = False
        if os.path.exists("20-21-22.xlsx"):
            try:
                import openpyxl
                wb = openpyxl.load_workbook("20-21-22.xlsx", data_only=True)
                if "Catalogo" in wb.sheetnames:
                    ws = wb["Catalogo"]
                    for r in range(3, ws.max_row + 1):
                        nombre = ws.cell(r, 1).value
                        if not nombre or str(nombre).strip().upper() == "TOTAL":
                            continue
                        stock = int(float(ws.cell(r, 2).value or 0))
                        costo = float(ws.cell(r, 3).value or 0)
                        venta = float(ws.cell(r, 4).value or 0)
                        cur.execute(
                            "INSERT OR IGNORE INTO productos (nombre, categoria, stock_actual, costo_unitario, precio_venta) VALUES (?, ?, ?, ?, ?)",
                            (str(nombre).strip(), "Catálogo Excel", stock, costo, venta)
                        )
                    cargados = True
            except Exception:
                cargados = False

        if not cargados:
            for nombre, cat, stock, costo, venta in CATALOGO_BASE_EXCEL:
                cur.execute(
                    "INSERT INTO productos (nombre, categoria, stock_actual, costo_unitario, precio_venta) VALUES (?, ?, ?, ?, ?)",
                    (nombre, cat, stock, costo, venta)
                )

    conn.commit()
    conn.close()
