import secrets
import unicodedata
from datetime import datetime
from typing import Dict, List, Optional
from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from database import get_conn, hash_password, init_db, verify_password

app = FastAPI(title="Casa e' Tabla - POS & Inventario en Tiempo Real")
app.mount("/static", StaticFiles(directory="static"), name="static")

SESIONES: Dict[str, dict] = {}

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, evento: str):
        for connection in list(self.active_connections):
            try:
                await connection.send_json({"evento": evento, "ts": datetime.now().isoformat()})
            except Exception:
                self.disconnect(connection)

ws_manager = ConnectionManager()

def _clave_producto(nombre: str) -> str:
    limpio = "".join(
        c for c in unicodedata.normalize("NFD", nombre.strip().lower())
        if unicodedata.category(c) != "Mn"
    )
    tokens = []
    for palabra in limpio.split():
        if len(palabra) > 4 and palabra.endswith("es"):
            palabra = palabra[:-2]
        elif len(palabra) > 3 and palabra.endswith("s"):
            palabra = palabra[:-1]
        tokens.append(palabra)
    return " ".join(tokens)

def _consolidar_duplicados_productos(conn):
    cur = conn.cursor()
    filas = cur.execute("SELECT * FROM productos ORDER BY id ASC").fetchall()
    grupos: Dict[str, list] = {}
    for f in filas:
        clave = _clave_producto(f["nombre"])
        grupos.setdefault(clave, []).append(f)

    for _, items in grupos.items():
        if len(items) > 1:
            principal = items[0]
            for dup in items[1:]:
                cur.execute("UPDATE items_cuenta SET producto_id = ? WHERE producto_id = ?", (principal["id"], dup["id"]))
                cur.execute(
                    """UPDATE productos
                       SET stock_actual = ?, costo_unitario = ?, precio_venta = ?
                       WHERE id = ?""",
                    (dup["stock_actual"], dup["costo_unitario"], dup["precio_venta"], principal["id"])
                )
                cur.execute("DELETE FROM productos WHERE id = ?", (dup["id"],))
    conn.commit()

@app.on_event("startup")
def startup_event():
    init_db()
    conn = get_conn()
    _consolidar_duplicados_productos(conn)
    conn.close()

# --- Esquemas ---
class LoginReq(BaseModel):
    username: str
    password: str

class RegistroVendedorReq(BaseModel):
    nombre: str = Field(..., min_length=2)
    username: str = Field(..., min_length=3)
    password: str = Field(..., min_length=4)

class ProductoReq(BaseModel):
    id: Optional[int] = None
    nombre: str = Field(..., min_length=2)
    categoria: str = "General"
    stock_actual: int = Field(..., ge=0)
    costo_unitario: float = Field(..., ge=0)
    precio_venta: float = Field(..., gt=0)

class AgregarItemReq(BaseModel):
    cliente: str = Field(..., min_length=1)
    producto_id: int
    cantidad: int = Field(..., ge=1)
    cuenta_id: Optional[int] = None

class AbonoReq(BaseModel):
    monto: float = Field(..., gt=0)
    metodo_pago: str = "Efectivo"

class CierreSemanaReq(BaseModel):
    etiqueta: Optional[str] = None

# --- Dependencias de Seguridad ---
def usuario_actual(authorization: Optional[str] = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sesión no iniciada.")
    token = authorization.split(" ", 1)[1].strip()
    user = SESIONES.get(token)
    if not user:
        raise HTTPException(status_code=401, detail="Token inválido o expirado.")
    return user

def solo_admin(user: dict = Depends(usuario_actual)) -> dict:
    if user["rol"] != "admin":
        raise HTTPException(status_code=403, detail="Acceso exclusivo para el Administrador.")
    return user

# --- Rutas Web y WebSocket ---
@app.get("/")
def index():
    return FileResponse("static/index.html")

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await ws_manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)

# --- Autenticación ---
@app.post("/api/auth/login")
def login(datos: LoginReq):
    conn = get_conn()
    user = conn.execute(
        "SELECT id, nombre, username, password_hash, rol FROM usuarios WHERE LOWER(username) = LOWER(?)",
        (datos.username.strip(),)
    ).fetchone()
    conn.close()

    if not user or not verify_password(datos.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos.")

    token = secrets.token_urlsafe(32)
    perfil = {
        "id": user["id"],
        "nombre": user["nombre"],
        "username": user["username"],
        "rol": user["rol"]
    }
    SESIONES[token] = perfil
    return {"token": token, "usuario": perfil}

@app.post("/api/auth/registro")
def registrar_vendedor(datos: RegistroVendedorReq):
    conn = get_conn()
    existe = conn.execute(
        "SELECT id FROM usuarios WHERE LOWER(username) = LOWER(?)",
        (datos.username.strip(),)
    ).fetchone()
    if existe:
        conn.close()
        raise HTTPException(status_code=400, detail="Ese nombre de usuario ya está registrado.")

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO usuarios (nombre, username, password_hash, rol, creado_en) VALUES (?, ?, ?, 'vendedor', ?)",
        (datos.nombre.strip(), datos.username.strip(), hash_password(datos.password), ahora)
    )
    conn.commit()
    user_id = cur.lastrowid
    conn.close()

    token = secrets.token_urlsafe(32)
    perfil = {
        "id": user_id,
        "nombre": datos.nombre.strip(),
        "username": datos.username.strip(),
        "rol": "vendedor"
    }
    SESIONES[token] = perfil
    return {"token": token, "usuario": perfil}

@app.get("/api/auth/me")
def me(user: dict = Depends(usuario_actual)):
    return user

# --- Productos ---
@app.get("/api/productos")
def listar_productos(user: dict = Depends(usuario_actual)):
    conn = get_conn()
    filas = conn.execute("SELECT * FROM productos WHERE activo = 1 ORDER BY nombre ASC").fetchall()
    conn.close()

    es_admin = user["rol"] == "admin"
    resultado = []
    for f in filas:
        item = {
            "id": f["id"],
            "nombre": f["nombre"],
            "categoria": f["categoria"],
            "stock_actual": f["stock_actual"],
            "precio_venta": f["precio_venta"],
        }
        if es_admin:
            util_unit = f["precio_venta"] - f["costo_unitario"]
            margen = round((util_unit / f["precio_venta"]) * 100, 1) if f["precio_venta"] > 0 else 0
            item["costo_unitario"] = f["costo_unitario"]
            item["utilidad_unitaria"] = round(util_unit, 2)
            item["margen_pct"] = margen
            item["valor_inventario_costo"] = round(f["stock_actual"] * f["costo_unitario"], 2)
            item["utilidad_potencial_stock"] = round(f["stock_actual"] * util_unit, 2)
        resultado.append(item)
    return resultado

@app.post("/api/productos")
async def crear_o_actualizar_producto(datos: ProductoReq, admin: dict = Depends(solo_admin)):
    conn = get_conn()
    cur = conn.cursor()
    nombre_limpio = datos.nombre.strip()
    clave_nueva = _clave_producto(nombre_limpio)

    objetivo = None
    if datos.id:
        objetivo = cur.execute("SELECT * FROM productos WHERE id = ?", (datos.id,)).fetchone()

    if not objetivo:
        todos = cur.execute("SELECT * FROM productos").fetchall()
        for fila in todos:
            if fila["nombre"].strip().lower() == nombre_limpio.lower() or _clave_producto(fila["nombre"]) == clave_nueva:
                objetivo = fila
                break

    if objetivo:
        nuevo_nombre = nombre_limpio if datos.id else objetivo["nombre"]
        cur.execute(
            """UPDATE productos
               SET nombre = ?, categoria = ?, stock_actual = ?, costo_unitario = ?, precio_venta = ?, activo = 1
               WHERE id = ?""",
            (nuevo_nombre, datos.categoria.strip(), datos.stock_actual, datos.costo_unitario, datos.precio_venta, objetivo["id"])
        )
        mensaje = f"Inventario actualizado para '{nuevo_nombre}' ({datos.stock_actual} und.)."
    else:
        cur.execute(
            """INSERT INTO productos (nombre, categoria, stock_actual, costo_unitario, precio_venta)
               VALUES (?, ?, ?, ?, ?)""",
            (nombre_limpio, datos.categoria.strip(), datos.stock_actual, datos.costo_unitario, datos.precio_venta)
        )
        mensaje = f"Producto '{nombre_limpio}' agregado al inventario."

    _consolidar_duplicados_productos(conn)
    conn.commit()
    conn.close()
    await ws_manager.broadcast("productos_actualizados")
    return {"mensaje": mensaje}

# --- Cuentas por Cliente del Período Activo ---
@app.get("/api/cuentas")
def listar_cuentas(user: dict = Depends(usuario_actual)):
    conn = get_conn()
    cuentas = conn.execute(
        """SELECT * FROM cuentas_cliente
           WHERE cierre_id IS NULL
           ORDER BY CASE WHEN estado = 'ABIERTA' THEN 0 ELSE 1 END, id DESC"""
    ).fetchall()

    es_admin = user["rol"] == "admin"
    salida = []
    for c in cuentas:
        items = conn.execute(
            "SELECT * FROM items_cuenta WHERE cuenta_id = ? ORDER BY id ASC", (c["id"],)
        ).fetchall()
        abonos = conn.execute(
            "SELECT * FROM abonos WHERE cuenta_id = ? ORDER BY id ASC", (c["id"],)
        ).fetchall()

        saldo_pendiente = max(0.0, round(c["total_venta"] - c["total_pagado"], 2))
        obj = {
            "id": c["id"],
            "cliente": c["cliente"],
            "estado": c["estado"],
            "total_venta": c["total_venta"],
            "total_pagado": c["total_pagado"],
            "saldo_pendiente": saldo_pendiente,
            "vendedor_nombre": c["vendedor_nombre"],
            "creado_en": c["creado_en"],
            "actualizado_en": c["actualizado_en"],
            "items": [
                {
                    "id": it["id"],
                    "producto_id": it["producto_id"],
                    "producto_nombre": it["producto_nombre"],
                    "cantidad": it["cantidad"],
                    "precio_unitario": it["precio_unitario"],
                    "subtotal": it["subtotal"],
                    **({"utilidad": it["utilidad"]} if es_admin else {})
                }
                for it in items
            ],
            "abonos": [
                {
                    "id": ab["id"],
                    "monto": ab["monto"],
                    "metodo_pago": ab["metodo_pago"],
                    "registrado_por": ab["registrado_por"],
                    "creado_en": ab["creado_en"]
                }
                for ab in abonos
            ]
        }
        if es_admin:
            obj["total_costo"] = c["total_costo"]
            obj["total_utilidad"] = c["total_utilidad"]
        salida.append(obj)

    conn.close()
    return salida

@app.post("/api/cuentas/agregar-item")
async def agregar_item_a_cliente(datos: AgregarItemReq, user: dict = Depends(usuario_actual)):
    conn = get_conn()
    cur = conn.cursor()

    prod = cur.execute("SELECT * FROM productos WHERE id = ? AND activo = 1", (datos.producto_id,)).fetchone()
    if not prod:
        conn.close()
        raise HTTPException(status_code=404, detail="Producto no encontrado.")
    if prod["stock_actual"] < datos.cantidad:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"Stock insuficiente para {prod['nombre']}. Disponible: {prod['stock_actual']}."
        )

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cliente_limpio = datos.cliente.strip()

    cuenta = None
    if datos.cuenta_id:
        cuenta = cur.execute("SELECT * FROM cuentas_cliente WHERE id = ? AND cierre_id IS NULL", (datos.cuenta_id,)).fetchone()
    if not cuenta:
        cuenta = cur.execute(
            """SELECT * FROM cuentas_cliente
               WHERE LOWER(cliente) = LOWER(?) AND estado = 'ABIERTA' AND cierre_id IS NULL
               ORDER BY id DESC LIMIT 1""",
            (cliente_limpio,)
        ).fetchone()

    if not cuenta:
        cur.execute(
            """INSERT INTO cuentas_cliente
               (cliente, estado, total_venta, total_costo, total_utilidad, total_pagado, vendedor_nombre, cierre_id, creado_en, actualizado_en)
               VALUES (?, 'ABIERTA', 0, 0, 0, 0, ?, NULL, ?, ?)""",
            (cliente_limpio, user["nombre"], ahora, ahora)
        )
        cuenta_id = cur.lastrowid
    else:
        cuenta_id = cuenta["id"]

    subtotal = round(prod["precio_venta"] * datos.cantidad, 2)
    costo_total_item = round(prod["costo_unitario"] * datos.cantidad, 2)
    utilidad_item = round(subtotal - costo_total_item, 2)

    item_existente = cur.execute(
        "SELECT * FROM items_cuenta WHERE cuenta_id = ? AND producto_id = ?",
        (cuenta_id, prod["id"])
    ).fetchone()

    if item_existente:
        cur.execute(
            """UPDATE items_cuenta
               SET cantidad = cantidad + ?, subtotal = subtotal + ?, utilidad = utilidad + ?
               WHERE id = ?""",
            (datos.cantidad, subtotal, utilidad_item, item_existente["id"])
        )
    else:
        cur.execute(
            """INSERT INTO items_cuenta
               (cuenta_id, producto_id, producto_nombre, cantidad, costo_unitario, precio_unitario, subtotal, utilidad, agregado_por, creado_en)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                cuenta_id, prod["id"], prod["nombre"], datos.cantidad,
                prod["costo_unitario"], prod["precio_venta"], subtotal, utilidad_item,
                user["nombre"], ahora
            )
        )

    cur.execute(
        "UPDATE productos SET stock_actual = stock_actual - ? WHERE id = ?",
        (datos.cantidad, prod["id"])
    )
    cur.execute(
        """UPDATE cuentas_cliente
           SET total_venta = total_venta + ?,
               total_costo = total_costo + ?,
               total_utilidad = total_utilidad + ?,
               estado = 'ABIERTA',
               actualizado_en = ?
           WHERE id = ?""",
        (subtotal, costo_total_item, utilidad_item, ahora, cuenta_id)
    )

    conn.commit()
    conn.close()
    await ws_manager.broadcast("venta_actualizada")
    return {"mensaje": f"Agregado {datos.cantidad}x {prod['nombre']} a {cliente_limpio}.", "cuenta_id": cuenta_id}

@app.post("/api/cuentas/{cuenta_id}/abonar")
async def registrar_abono(cuenta_id: int, datos: AbonoReq, user: dict = Depends(usuario_actual)):
    conn = get_conn()
    cur = conn.cursor()
    cuenta = cur.execute("SELECT * FROM cuentas_cliente WHERE id = ?", (cuenta_id,)).fetchone()
    if not cuenta:
        conn.close()
        raise HTTPException(status_code=404, detail="Cuenta no encontrada.")

    saldo = round(cuenta["total_venta"] - cuenta["total_pagado"], 2)
    if datos.monto > saldo + 0.01:
        conn.close()
        raise HTTPException(status_code=400, detail=f"El monto excede lo que debe el cliente (${saldo:,.0f}).")

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    nuevo_pagado = round(cuenta["total_pagado"] + datos.monto, 2)
    nuevo_estado = "PAGADA" if nuevo_pagado >= cuenta["total_venta"] - 0.01 else "ABIERTA"

    cur.execute(
        "INSERT INTO abonos (cuenta_id, monto, metodo_pago, registrado_por, creado_en) VALUES (?, ?, ?, ?, ?)",
        (cuenta_id, datos.monto, datos.metodo_pago, user["nombre"], ahora)
    )
    cur.execute(
        "UPDATE cuentas_cliente SET total_pagado = ?, estado = ?, actualizado_en = ? WHERE id = ?",
        (nuevo_pagado, nuevo_estado, ahora, cuenta_id)
    )

    conn.commit()
    conn.close()
    await ws_manager.broadcast("abono_registrado")
    return {"mensaje": "Pago registrado.", "estado": nuevo_estado}

# --- Resumen Financiero y Cierre Semanal (Exclusivo Administrador) ---
@app.get("/api/admin/resumen")
def resumen_admin(admin: dict = Depends(solo_admin)):
    conn = get_conn()
    totales = conn.execute(
        """SELECT
            COALESCE(SUM(total_venta), 0) AS ventas_totales,
            COALESCE(SUM(total_utilidad), 0) AS utilidad_total,
            COALESCE(SUM(total_pagado), 0) AS recaudado_total,
            COALESCE(SUM(total_venta - total_pagado), 0) AS cartera_pendiente
           FROM cuentas_cliente
           WHERE cierre_id IS NULL"""
    ).fetchone()

    inv = conn.execute(
        """SELECT
            COALESCE(SUM(stock_actual), 0) AS unidades_stock,
            COALESCE(SUM(stock_actual * costo_unitario), 0) AS valor_inventario,
            COALESCE(SUM(stock_actual * (precio_venta - costo_unitario)), 0) AS utilidad_potencial
           FROM productos WHERE activo = 1"""
    ).fetchone()
    conn.close()

    return {
        "ventas_totales": round(totales["ventas_totales"], 2),
        "utilidad_total": round(totales["utilidad_total"], 2),
        "recaudado_total": round(totales["recaudado_total"], 2),
        "cartera_pendiente": round(totales["cartera_pendiente"], 2),
        "unidades_stock": inv["unidades_stock"],
        "valor_inventario": round(inv["valor_inventario"], 2),
        "utilidad_potencial": round(inv["utilidad_potencial"], 2)
    }

@app.get("/api/admin/cierres-semanales")
def listar_cierres_semanales(admin: dict = Depends(solo_admin)):
    conn = get_conn()
    filas = conn.execute("SELECT * FROM cierres_semanales ORDER BY id DESC").fetchall()
    conn.close()
    return [dict(f) for f in filas]

@app.post("/api/admin/cerrar-semana")
async def cerrar_semana_y_reiniciar(datos: CierreSemanaReq, admin: dict = Depends(solo_admin)):
    conn = get_conn()
    cur = conn.cursor()

    totales = cur.execute(
        """SELECT
            COUNT(*) AS total_cuentas,
            COALESCE(SUM(total_venta), 0) AS ventas_totales,
            COALESCE(SUM(total_utilidad), 0) AS utilidad_total,
            COALESCE(SUM(total_pagado), 0) AS recaudado_total,
            COALESCE(SUM(total_venta - total_pagado), 0) AS cartera_pendiente
           FROM cuentas_cliente
           WHERE cierre_id IS NULL"""
    ).fetchone()

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    etiqueta = (datos.etiqueta or "").strip() or f"Cierre semana ({datetime.now().strftime('%d/%m/%Y')})"

    cur.execute(
        """INSERT INTO cierres_semanales
           (etiqueta, ventas_totales, utilidad_total, recaudado_total, cartera_pendiente, total_cuentas, cerrado_por, cerrado_en)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            etiqueta,
            round(totales["ventas_totales"], 2),
            round(totales["utilidad_total"], 2),
            round(totales["recaudado_total"], 2),
            round(totales["cartera_pendiente"], 2),
            totales["total_cuentas"],
            admin["nombre"],
            ahora
        )
    )
    cierre_id = cur.lastrowid

    # Archivar cuentas del período actual para que ventas y utilidad queden en 0
    cur.execute("UPDATE cuentas_cliente SET cierre_id = ? WHERE cierre_id IS NULL", (cierre_id,))
    conn.commit()
    conn.close()

    await ws_manager.broadcast("semana_cerrada")
    return {
        "mensaje": f"Semana guardada en historial ('{etiqueta}') y contadores reiniciados a $0.",
        "cierre_id": cierre_id,
        "utilidad_guardada": round(totales["utilidad_total"], 2)
    }
