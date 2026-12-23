"""
db.py
-----
Módulo central de acceso a la base de datos del sistema de gestión
de la panadería. La base de datos vive en Supabase (Postgres) para
que el equipo pueda usar el sistema desde varios dispositivos a la vez.

La cadena de conexión se lee desde `st.secrets["postgres"]["url"]`
(ver .streamlit/secrets.toml en desarrollo, o los "Secrets" del panel
de Streamlit Community Cloud en producción) — nunca queda en el código.

Las conexiones salen de un pool cacheado a nivel de proceso (no se abre
una conexión TCP/TLS nueva contra Supabase en cada `conectar()`, que
sale ~800ms por el handshake — con el pool baja a ~10-20ms).
"""

import functools
import threading
import time
import uuid

# Subir este número cada vez que inicializar_db() cambie el esquema
# (tabla, columna o migración nueva). app.py lo usa como clave del caché
# de la inicialización: Streamlit Cloud, al recibir un push, recarga el
# código sin reiniciar el proceso, y sin esta clave el caché viejo hacía
# que la migración nueva nunca corriera (pasó el 2026-11-04).
VERSION_ESQUEMA = 8

import streamlit as st
import psycopg2
import psycopg2.extras
from psycopg2.pool import ThreadedConnectionPool


# Medición por pantalla: cuántas consultas llegan a Supabase y cuánto
# tardan. Cada sesión de Streamlit corre su script en su propio hilo, así
# que el contador es por hilo (no se mezclan usuarios). Solo cuenta las
# consultas reales: lo que sale del caché no pasa por aquí.
_metricas = threading.local()

# Marca, por hilo, que se está dentro de una función `cache_lectura`
# (solo lectura): ahí `conectar()` entrega la conexión en autocommit.
_estado = threading.local()


def reiniciar_metricas() -> None:
    _metricas.consultas = 0
    _metricas.segundos = 0.0


def _sumar_consulta(segundos: float) -> None:
    _metricas.consultas = getattr(_metricas, "consultas", 0) + 1
    _metricas.segundos = getattr(_metricas, "segundos", 0.0) + segundos


def metricas_consultas() -> dict:
    return {"consultas": getattr(_metricas, "consultas", 0),
            "segundos": getattr(_metricas, "segundos", 0.0)}


class _CursorMedido(psycopg2.extras.RealDictCursor):
    """Cursor que suma cada consulta a la medición de la pantalla. Va como
    `cursor_factory` del pool, así cuenta tanto `conn.execute()` como las
    consultas hechas con `conn.cursor()` (antes estas no se contaban, y
    escondieron ~30 consultas al abrir un pedido)."""

    def execute(self, query, vars=None):
        inicio = time.perf_counter()
        try:
            return super().execute(query, vars)
        finally:
            _sumar_consulta(time.perf_counter() - inicio)

    def executemany(self, query, vars_list):
        inicio = time.perf_counter()
        try:
            return super().executemany(query, vars_list)
        finally:
            _sumar_consulta(time.perf_counter() - inicio)


class _ConexionConExecute:
    """Envuelve una conexión psycopg2 tomada del pool para agregarle un
    método `.execute()` a nivel de conexión, igual que trae sqlite3
    nativamente. psycopg2 solo permite ejecutar consultas desde un
    cursor — sin este envoltorio, habría que reescribir cada
    `conn.execute(...)` de los 8 módulos de negocio por
    `cursor = conn.cursor(); cursor.execute(...)`. Todo lo demás
    (placeholders %s, RETURNING en vez de lastrowid, etc.) sí hubo que
    ajustarlo módulo por módulo — esto solo evita ese cambio en
    particular, que era puramente mecánico.

    `close()` no cierra la conexión TCP: la devuelve al pool para que
    la reutilice el próximo `conectar()`. Antes de devolverla, hace
    rollback por las dudas (si el caller ya hizo commit, es un no-op;
    si quedó una transacción de solo lectura sin cerrar, la descarta),
    para que la conexión vuelva al pool en estado limpio."""

    def __init__(self, conn, pool, clave):
        self._conn = conn
        self._pool = pool
        self._clave = clave

    def execute(self, query, params=None):
        cursor = self._conn.cursor()
        cursor.execute(query, params or ())
        return cursor

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        self._conn.commit()
        # Toda escritura del sistema pasa por acá: al confirmarla se
        # invalida el caché de lecturas (ver `cache_lectura`), así la
        # próxima pantalla ya ve el dato nuevo. st.cache_data es global al
        # proceso, así que esto también refresca a los demás usuarios
        # conectados al mismo tiempo.
        st.cache_data.clear()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        try:
            if self._conn.autocommit:
                # Conexión de solo lectura: no abrió transacción, no hay
                # nada que deshacer. Vuelve al pool en modo normal.
                self._conn.autocommit = False
            else:
                self._conn.rollback()
        except psycopg2.Error:
            pass
        self._pool.putconn(self._conn, key=self._clave, close=self._conn.closed != 0)


@st.cache_resource
def _pool() -> ThreadedConnectionPool:
    return ThreadedConnectionPool(
        minconn=1,
        maxconn=10,
        dsn=st.secrets["postgres"]["url"],
        cursor_factory=_CursorMedido,
    )


def conectar() -> _ConexionConExecute:
    """Toma una conexión del pool (no abre una nueva contra Supabase
    salvo que el pool todavía no tenga ninguna libre) y la retorna
    envuelta para poder seguir usando `fila["campo"]` y `.execute()`
    como con sqlite3.

    Cada llamada usa una clave propia (no la comparte por hilo) para
    que dos `conectar()` seguidos dentro del mismo render de Streamlit
    tomen conexiones independientes del pool, sin pisarse si alguna
    quedara abierta más tiempo que otra.
    """
    clave = uuid.uuid4().hex
    conn = _pool().getconn(key=clave)
    if getattr(_estado, "solo_lectura", False):
        # Lecturas: sin transacción. psycopg2 manda un BEGIN aparte antes
        # de la primera consulta y close() un ROLLBACK; contra Supabase
        # (São Paulo) cada uno es un viaje de red (~0,14 s desde Streamlit
        # Cloud), así que una lectura costaba 3 viajes en vez de 1.
        try:
            conn.autocommit = True
        except psycopg2.Error:
            pass
    return _ConexionConExecute(conn, _pool(), clave)


def cache_lectura(func):
    """Decorador para las funciones de solo lectura de los módulos de
    negocio. Streamlit re-ejecuta todo el script en cada click (cambiar
    de pestaña, mover un slider, elegir una opción en un selectbox), y sin
    caché cada rerun volvía a mandar todas las consultas de la pantalla a
    Supabase — cada una es un viaje de red real, y desde el celular o la
    tablet eso se nota todavía más.

    El caché se vacía solo en cada `commit()` (ver `_ConexionConExecute`),
    así que después de guardar algo nunca se muestra un dato viejo. El
    `ttl` es solo un respaldo por si alguien edita la base por fuera de la
    app (panel de Supabase, migrar_datos.py).

    Estas funciones solo leen, así que sus conexiones van en autocommit
    (ver `conectar()`): un viaje de red por consulta en vez de tres."""
    @functools.wraps(func)
    def solo_lectura(*args, **kwargs):
        previo = getattr(_estado, "solo_lectura", False)
        _estado.solo_lectura = True
        try:
            return func(*args, **kwargs)
        finally:
            _estado.solo_lectura = previo

    return st.cache_data(ttl=600, show_spinner=False)(solo_lectura)


def inicializar_db() -> None:
    """Crea todas las tablas del sistema si es que no existen aún.

    Es seguro llamar esta función cada vez que arranca el programa:
    no borra ni duplica datos existentes.
    """
    conn = conectar()
    # Todas las sentencias se mandan juntas en un solo execute(): contra
    # Supabase cada execute es un viaje de red, y este arranque corre al
    # despertar la app (cuando también hay que llenar el caché).
    sentencias = []

    # --- Módulo de Costeo -------------------------------------------------

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS ingredientes (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            nombre TEXT NOT NULL UNIQUE,
            unidad_base TEXT NOT NULL CHECK (unidad_base IN ('gr', 'ml', 'unidad')),
            precio_actual REAL NOT NULL CHECK (precio_actual >= 0),
            proveedor TEXT,
            fecha_actualizacion TEXT NOT NULL
        );
    """)

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS historial_precios_ingredientes (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            ingrediente_id INTEGER NOT NULL REFERENCES ingredientes(id) ON DELETE CASCADE,
            precio REAL NOT NULL,
            fecha TEXT NOT NULL
        );
    """)

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS recetas (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            nombre TEXT NOT NULL UNIQUE,
            precio_venta REAL NOT NULL CHECK (precio_venta >= 0),
            margen_objetivo REAL NOT NULL DEFAULT 0.4,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            notas TEXT,
            tiempo_preparacion_min REAL NOT NULL DEFAULT 0,
            unidades_por_lote INTEGER NOT NULL DEFAULT 1,
            consumo_kwh_programa REAL NOT NULL DEFAULT 0
        );
    """)

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS receta_ingredientes (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            receta_id INTEGER NOT NULL REFERENCES recetas(id) ON DELETE CASCADE,
            ingrediente_id INTEGER NOT NULL REFERENCES ingredientes(id) ON DELETE RESTRICT,
            cantidad REAL NOT NULL CHECK (cantidad > 0),
            UNIQUE (receta_id, ingrediente_id)
        );
    """)

    # --- Módulo de Stock (ver stock.py) -------------------------------------
    # `tipo` distingue ingredientes (harina, aceite) de insumos (bolsas,
    # cajas, etiquetas): ambos viven en la misma tabla y se manejan igual;
    # cada modelo de bolsa es su propio ítem. `stock_minimo` está en la
    # unidad base. La cantidad actual NO se guarda: es la suma de
    # movimientos_stock.

    sentencias.append("""
        ALTER TABLE ingredientes ADD COLUMN IF NOT EXISTS tipo TEXT NOT NULL DEFAULT 'ingrediente'
            CHECK (tipo IN ('ingrediente', 'insumo'));
        ALTER TABLE ingredientes ADD COLUMN IF NOT EXISTS stock_minimo REAL NOT NULL DEFAULT 0
            CHECK (stock_minimo >= 0);
    """)

    # `cantidad` va con signo y en unidad base (compra/ajuste positivo,
    # uso/merma negativo). Las compras guardan además el formato en que
    # se compró (ej. "2 × 500 ml") y lo pagado, para trazabilidad.
    sentencias.append("""
        CREATE TABLE IF NOT EXISTS movimientos_stock (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            ingrediente_id INTEGER NOT NULL REFERENCES ingredientes(id) ON DELETE CASCADE,
            tipo TEXT NOT NULL CHECK (tipo IN ('compra', 'uso', 'merma', 'ajuste')),
            cantidad REAL NOT NULL CHECK (cantidad <> 0),
            formato TEXT,
            precio_total REAL CHECK (precio_total IS NULL OR precio_total >= 0),
            nota TEXT,
            fecha TEXT NOT NULL
        );
    """)
    sentencias.append("""
        CREATE INDEX IF NOT EXISTS idx_movimientos_stock_ingrediente
            ON movimientos_stock (ingrediente_id);
    """)

    # --- Módulo de Flujo de caja -------------------------------------------

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS movimientos_caja (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tipo TEXT NOT NULL CHECK (tipo IN ('ingreso', 'gasto')),
            monto REAL NOT NULL CHECK (monto > 0),
            medio_pago TEXT NOT NULL CHECK (medio_pago IN ('efectivo', 'debito', 'credito', 'transferencia')),
            categoria TEXT,
            descripcion TEXT,
            fecha TEXT NOT NULL
        );
    """)

    # --- Módulo de Comisiones de medios de pago -----------------------------
    # Fila única (id = 1) con las tasas de comisión que cobra el medio de
    # pago electrónico (ej. Mercado Pago Point) por cobrar con tarjeta.
    # Se usan para registrar automáticamente un gasto por comisión en Caja
    # cuando se cobra un pedido con débito o crédito (ver pedidos.py).
    # Los porcentajes se guardan como fracción (ej. 0.0219 = 2,19%).

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS configuracion_comisiones (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            tasa_debito_pct REAL NOT NULL DEFAULT 0 CHECK (tasa_debito_pct >= 0),
            tasa_credito_pct REAL NOT NULL DEFAULT 0 CHECK (tasa_credito_pct >= 0),
            iva_pct REAL NOT NULL DEFAULT 0 CHECK (iva_pct >= 0)
        );
    """)
    sentencias.append("""
        INSERT INTO configuracion_comisiones (id, tasa_debito_pct, tasa_credito_pct, iva_pct)
        VALUES (1, 0.0219, 0.0269, 0.19)
        ON CONFLICT (id) DO NOTHING;
    """)

    # --- Módulo de Costos indirectos ---------------------------------------
    # Fila única (id = 1) con los parámetros globales para prorratear
    # costos indirectos al costeo de cada receta.

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS configuracion_costos (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            costo_empaque_unidad REAL NOT NULL DEFAULT 0 CHECK (costo_empaque_unidad >= 0),
            valor_hora_mano_obra REAL NOT NULL DEFAULT 0 CHECK (valor_hora_mano_obra >= 0),
            tarifa_electrica_kwh REAL NOT NULL DEFAULT 0 CHECK (tarifa_electrica_kwh >= 0),
            factor_descuento_luz REAL NOT NULL DEFAULT 1 CHECK (factor_descuento_luz >= 0 AND factor_descuento_luz <= 1)
        );
    """)
    sentencias.append("""
        INSERT INTO configuracion_costos
            (id, costo_empaque_unidad, valor_hora_mano_obra, tarifa_electrica_kwh, factor_descuento_luz)
        VALUES (1, 0, 0, 0, 1)
        ON CONFLICT (id) DO NOTHING;
    """)

    # --- Módulo de Producción (capacidad diaria) ----------------------------
    # Fila única (id = 1): cuántas horas al día se dedican a producir,
    # usada junto con tiempo_preparacion_min/unidades_por_lote de cada
    # receta para calcular cuánto se puede comprometer por día (Pedidos).

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS configuracion_produccion (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            horas_disponibles_dia REAL NOT NULL DEFAULT 0 CHECK (horas_disponibles_dia >= 0)
        );
    """)
    sentencias.append("""
        INSERT INTO configuracion_produccion (id, horas_disponibles_dia)
        VALUES (1, 0)
        ON CONFLICT (id) DO NOTHING;
    """)

    # --- Módulo de Clientes --------------------------------------------------

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS clientes (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            nombre TEXT NOT NULL,
            telefono TEXT,
            direccion TEXT,
            notas TEXT,
            fecha_creacion TEXT NOT NULL
        );
    """)

    # --- Módulo de Pedidos ---------------------------------------------------

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS pedidos (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE RESTRICT,
            fecha_entrega TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'recibido'
                CHECK (estado IN ('recibido', 'confirmado', 'en_produccion', 'listo', 'entregado', 'cancelado')),
            pagado BOOLEAN NOT NULL DEFAULT FALSE,
            medio_pago TEXT CHECK (medio_pago IN ('efectivo', 'debito', 'credito', 'transferencia')),
            notas TEXT,
            fecha_creacion TEXT NOT NULL,
            canal_origen TEXT CHECK (canal_origen IN ('whatsapp', 'presencial', 'instagram', 'otro')),
            fecha_entregado TEXT,
            fecha_pago TEXT
        );
    """)

    # Migración de bases creadas antes del flujo de estados completo
    # (recibido → confirmado → en producción → listo → entregado), cuando
    # solo existían pendiente/confirmado/entregado/cancelado y entregar y
    # cobrar eran una sola acción. Es idempotente: las columnas usan
    # IF NOT EXISTS y el cambio de CHECK solo corre si el CHECK vigente
    # todavía no conoce 'recibido' (en una base ya migrada no hace nada).
    sentencias.append("""
        ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS canal_origen TEXT
            CHECK (canal_origen IN ('whatsapp', 'presencial', 'instagram', 'otro'));
        ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS fecha_entregado TEXT;
        ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS fecha_pago TEXT;
    """)
    sentencias.append("""
        DO $$
        DECLARE
            r RECORD;
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'pedidos'::regclass
                  AND conname = 'pedidos_estado_check'
                  AND position('recibido' in pg_get_constraintdef(oid)) > 0
            ) THEN
                -- Se borra el CHECK viejo de estado sin depender de su
                -- nombre (cualquier CHECK de pedidos que mencione 'pendiente').
                FOR r IN
                    SELECT conname FROM pg_constraint
                    WHERE conrelid = 'pedidos'::regclass AND contype = 'c'
                      AND position('pendiente' in pg_get_constraintdef(oid)) > 0
                LOOP
                    EXECUTE 'ALTER TABLE pedidos DROP CONSTRAINT ' || quote_ident(r.conname);
                END LOOP;
                ALTER TABLE pedidos DROP CONSTRAINT IF EXISTS pedidos_estado_check;
                UPDATE pedidos SET estado = 'recibido' WHERE estado = 'pendiente';
                ALTER TABLE pedidos ALTER COLUMN estado SET DEFAULT 'recibido';
                ALTER TABLE pedidos ADD CONSTRAINT pedidos_estado_check CHECK
                    (estado IN ('recibido', 'confirmado', 'en_produccion', 'listo', 'entregado', 'cancelado'));
                -- Los pedidos ya entregados/pagados no guardaban cuándo:
                -- se usa la fecha de entrega como mejor aproximación.
                UPDATE pedidos SET fecha_entregado = fecha_entrega
                    WHERE estado = 'entregado' AND fecha_entregado IS NULL;
                UPDATE pedidos SET fecha_pago = fecha_entrega
                    WHERE pagado AND fecha_pago IS NULL;
            END IF;
        END $$;
    """)

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS pedido_items (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            pedido_id INTEGER NOT NULL REFERENCES pedidos(id) ON DELETE CASCADE,
            receta_id INTEGER NOT NULL REFERENCES recetas(id) ON DELETE RESTRICT,
            cantidad INTEGER NOT NULL CHECK (cantidad > 0),
            precio_unitario REAL NOT NULL CHECK (precio_unitario >= 0),
            UNIQUE (pedido_id, receta_id)
        );
    """)

    # --- Stock ligado a recetas y pedidos (ver stock.py) -----------------------
    # `recetas.empaque_ingrediente_id`: la bolsa (ítem de stock) que usa esa
    # receta, 1 por unidad vendida. Su precio reemplaza al empaque fijo de
    # configuracion_costos; sin bolsa asignada se sigue usando el fijo.
    # `movimientos_stock.pedido_id`: de qué pedido salió un movimiento 'uso',
    # para descontar una sola vez y poder revertir si el pedido vuelve atrás.
    sentencias.append("""
        ALTER TABLE recetas ADD COLUMN IF NOT EXISTS empaque_ingrediente_id INTEGER
            REFERENCES ingredientes(id) ON DELETE SET NULL;
        ALTER TABLE movimientos_stock ADD COLUMN IF NOT EXISTS pedido_id INTEGER
            REFERENCES pedidos(id) ON DELETE SET NULL;
        CREATE INDEX IF NOT EXISTS idx_movimientos_stock_pedido ON movimientos_stock (pedido_id);
    """)

    # `ingredientes.categoria`: solo para tipo 'insumo' (empaque, papel,
    # proteccion, limpieza, otro; ver ingredientes.CATEGORIAS_INSUMO). Un
    # ingrediente no tiene categoría. Las recetas solo ofrecen como bolsa los
    # insumos de categoría 'empaque'. Migración de lo cargado en la v4: los
    # insumos que ya eran la bolsa de alguna receta, o que se llaman
    # bolsa/caja/empaque, pasan a 'empaque'; el resto de insumos a 'otro'
    # (se corrige en Stock → Configurar). Idempotente: solo toca categoria NULL.
    # Ojo: aquí no se puede usar LIKE '%…%': conn.execute pasa params y
    # psycopg2 toma cada % como marcador (dio IndexError el 2026-11-17).
    sentencias.append("""
        ALTER TABLE ingredientes ADD COLUMN IF NOT EXISTS categoria TEXT;
        UPDATE ingredientes SET categoria = 'empaque'
            WHERE tipo = 'insumo' AND categoria IS NULL
              AND (id IN (SELECT empaque_ingrediente_id FROM recetas WHERE empaque_ingrediente_id IS NOT NULL)
                   OR strpos(lower(nombre), 'bolsa') > 0 OR strpos(lower(nombre), 'caja') > 0
                   OR strpos(lower(nombre), 'empaque') > 0);
        UPDATE ingredientes SET categoria = 'otro' WHERE tipo = 'insumo' AND categoria IS NULL;
    """)

    # --- Módulo de Cobranza ---------------------------------------------------
    # Fila única (id = 1): a los cuántos días desde la entrega se considera
    # que corresponde recordarle el pago a un cliente que no ha pagado. No
    # es un plazo de pago, solo el umbral del aviso (ver pedidos.py).

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS configuracion_cobranza (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            dias_recordatorio INTEGER NOT NULL DEFAULT 3 CHECK (dias_recordatorio >= 0)
        );
    """)
    sentencias.append("""
        INSERT INTO configuracion_cobranza (id, dias_recordatorio)
        VALUES (1, 3)
        ON CONFLICT (id) DO NOTHING;
    """)

    # --- Módulo de WhatsApp (ver whatsapp.py) --------------------------------
    # Historial de cada mensaje de WhatsApp Business enviado por un pedido
    # (pedido creado, confirmado, recordatorio de pago, pagado), haya salido
    # bien o mal. Sirve para auditar envíos y para no perder el rastro de un
    # envío fallido (número inválido, plantilla no aprobada, etc.).

    sentencias.append("""
        CREATE TABLE IF NOT EXISTS mensajes_whatsapp (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            pedido_id INTEGER NOT NULL REFERENCES pedidos(id) ON DELETE CASCADE,
            tipo TEXT NOT NULL CHECK (tipo IN
                ('pedido_creado', 'pedido_confirmado', 'recordatorio_pago', 'pedido_pagado')),
            telefono TEXT NOT NULL,
            estado TEXT NOT NULL CHECK (estado IN ('enviado', 'fallido')),
            error TEXT,
            fecha_envio TEXT NOT NULL
        );
    """)

    # `recetas.consumo_kwh_medido`: el kWh de la receta se midió con un
    # medidor (programa completo, un pan) y se usa tal cual; si es FALSE es
    # el teórico de la máquina y se le aplica `factor_descuento_luz`.
    # Agregado 2026-12-11 (v6) con la primera medición: queque/pan de pascua.
    sentencias.append("""
        ALTER TABLE recetas ADD COLUMN IF NOT EXISTS consumo_kwh_medido BOOLEAN NOT NULL DEFAULT FALSE;
    """)

    # `pedidos.fecha_incobrable`: cuándo se dio por perdido un pedido
    # entregado que nunca se pagó (NULL = no es incobrable). Es una marca
    # del eje de pago, no un estado: el pedido sigue 'entregado'.
    # Agregado 2026-12-14 (v7).
    sentencias.append("""
        ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS fecha_incobrable TEXT;
        ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS motivo_incobrable TEXT;
    """)

    # WhatsApp (Etapa 5, 2026-12-23): las 6 plantillas aprobadas reemplazan
    # a las 4 del primer diseño (se mantienen en el CHECK por si hay
    # registros viejos), `wamid` guarda el id que devuelve Meta y
    # `configuracion_whatsapp` tiene el interruptor general y los datos de
    # transferencia (en la base y no en el repo, que es público).
    sentencias.append("""
        ALTER TABLE mensajes_whatsapp ADD COLUMN IF NOT EXISTS wamid TEXT;
        CREATE INDEX IF NOT EXISTS idx_mensajes_whatsapp_pedido ON mensajes_whatsapp (pedido_id);
        DO $$
        DECLARE r RECORD;
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'mensajes_whatsapp'::regclass AND contype = 'c'
                  AND position('pedido_en_horno' in pg_get_constraintdef(oid)) > 0
            ) THEN
                FOR r IN
                    SELECT conname FROM pg_constraint
                    WHERE conrelid = 'mensajes_whatsapp'::regclass AND contype = 'c'
                      AND position('pedido_creado' in pg_get_constraintdef(oid)) > 0
                LOOP
                    EXECUTE 'ALTER TABLE mensajes_whatsapp DROP CONSTRAINT ' || quote_ident(r.conname);
                END LOOP;
                ALTER TABLE mensajes_whatsapp ADD CONSTRAINT mensajes_whatsapp_tipo_check CHECK (tipo IN
                    ('pedido_confirmado', 'pedido_en_horno', 'pedido_listo', 'pedido_entregado',
                     'pedido_entregado_por_pagar', 'recordatorio_pago', 'pedido_creado', 'pedido_pagado'));
            END IF;
        END $$;
        CREATE TABLE IF NOT EXISTS configuracion_whatsapp (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            envios_activos BOOLEAN NOT NULL DEFAULT FALSE,
            datos_pago TEXT
        );
        INSERT INTO configuracion_whatsapp (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
    """)

    conn.execute("\n".join(sentencias))
    conn.commit()
    conn.close()
