"""
Prueba de la app completa con AppTest contra la base REAL de Supabase,
sin dejar rastro: todo corre en una sola transacción que se deshace al
final (ROLLBACK). Los commit() de la app no confirman nada.

Recorre las 9 páginas y todas sus pestañas, y guarda un pedido de prueba
desde "Nuevo pedido" (la tabla de productos se simula: AppTest no puede
editar un st.data_editor).

Uso (desde cualquier carpeta; necesita pg8000 y la red que llegue a Supabase):
    py -X utf8 pruebas/prueba_app_rollback.py <carpeta del proyecto> <carpeta respaldos_supabase>

Ojo: las secuencias de Postgres no se deshacen, así que cada corrida
"gasta" números de pedido (quedan saltos en la numeración).
"""
import os, ssl, sys, tomllib, types
from urllib.parse import unquote, urlparse
import pg8000.dbapi
pg8000.dbapi.paramstyle = "pyformat"
PROY, RESP = sys.argv[1], sys.argv[2]
sec = tomllib.load(open(os.path.join(PROY, ".streamlit/secrets.toml"), "rb"))
u = urlparse(sec["postgres"]["url"])
ctx = ssl.create_default_context(cafile=os.path.join(RESP, "ca", "prod-ca-2021.crt"))
raw = pg8000.dbapi.connect(user=unquote(u.username), password=unquote(u.password), host=u.hostname,
                           port=u.port, database=u.path.lstrip("/"), ssl_context=ctx, timeout=60)
import datetime as _dt
def lit(v):
    if v is None: return "NULL"
    if isinstance(v, bool): return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)): return repr(v)
    if isinstance(v, _dt.datetime): return "'" + v.isoformat() + "'::timestamp"
    if isinstance(v, _dt.date): return "'" + v.isoformat() + "'::date"
    if isinstance(v, (list, tuple)): return "ARRAY[" + ",".join(lit(x) for x in v) + "]"
    return "'" + str(v).replace("'", "''") + "'"
def render(q, p):
    if not p: return q
    if isinstance(p, dict): return q % {k: lit(v) for k, v in p.items()}
    return q % tuple(lit(x) for x in p)
class Cur:
    def __init__(s): s.c = raw.cursor()
    def _d(s, r): return None if r is None else dict(zip([d[0] for d in s.c.description], r))
    def execute(s, q, p=()): s.c.execute(render(q, p)); return s
    def executemany(s, q, ps):
        for p in ps: s.c.execute(render(q, p))
        return s
    def fetchone(s): return s._d(s.c.fetchone())
    def fetchall(s): return [s._d(r) for r in s.c.fetchall()]
class Conn:
    def execute(s, q, p=()): return Cur().execute(q, p)
    def cursor(s): return Cur()
    def commit(s): pass
    def rollback(s): pass
    def close(s): pass
db = types.ModuleType("db"); db.conectar = lambda: Conn(); db.cache_lectura = lambda f: f
db.VERSION_ESQUEMA = 8; db.inicializar_db = lambda: None
db.metricas_consultas = lambda: {"consultas": 0, "segundos": 0.0}; db.reiniciar_metricas = lambda: None
sys.modules["db"] = db
auth = types.ModuleType("auth"); auth.mostrar_login = lambda: None; auth.mostrar_sesion_activa = lambda: None
sys.modules["auth"] = auth
sys.path.insert(0, PROY); os.chdir(PROY)

# Ninguna prueba debe llegar a Meta: cualquier envío real falla de inmediato.
import requests as _rq
def _sin_red(*a, **k): raise AssertionError("la prueba intentó conectarse a Meta de verdad")
_rq.post = _sin_red

from streamlit.testing.v1 import AppTest
def errores(at):
    return [e.value for e in at.exception] + [e.value for e in at.error]
import streamlit as st
_orig_nav = st.navigation
DESTINO = {"titulo": None}
def _nav(paginas, **kw):
    elegido = _orig_nav(paginas, **kw)
    if DESTINO["titulo"]:
        for grupo in paginas.values():
            for pg in grupo:
                if pg.title == DESTINO["titulo"]:
                    elegido._can_be_called = False
                    pg._can_be_called = True
                    return pg
    return elegido
st.navigation = _nav

# La línea de tiempo es un componente propio que AppTest no puede tocar:
# se reemplaza por uno que devuelve el paso indicado en ELEGIDO[key].
ELEGIDO = {}
_orig_comp = st.components.v2.component
def _comp(nombre, **kw):
    if nombre != "linea_tiempo_pedido": return _orig_comp(nombre, **kw)
    # Como el real, entrega el clic una sola vez (si no, cada st.rerun lo repetiría).
    return lambda data=None, key=None, **k: types.SimpleNamespace(elegido=ELEGIDO.pop(key, None))
st.components.v2.component = _comp

def ir(at, titulo):
    DESTINO["titulo"] = titulo
    at.run()
    err = errores(at)
    print(f"{titulo:24s}", "OK" if not err else err)
    return at

try:
    at = AppTest.from_file(os.path.join(PROY, "app.py"), default_timeout=180)
    at.session_state["usuario"] = {"email": "prueba@x", "id": "1"}
    for t in ["Inicio", "Pedidos", "Clientes", "Flujo de caja", "Por cobrar", "Recetas", "Inventario",
              "Ajustes"]:
        ir(at, t)
    VISTAS = {
        "Pedidos": ("vista_pedidos", ["Planificación", "Agenda", "Nuevo pedido", "Línea de producción"]),
        "Flujo de caja": ("vista_caja", ["Registrar ingreso", "Registrar gasto", "Movimientos", "Reporte por período"]),
        "Por cobrar": ("vista_por_cobrar", ["Por cobrar", "Incobrables"]),
        "Recetas": ("vista_recetas", ["Reporte de rentabilidad", "Crear receta", "Editar ingredientes", "Detalle de receta"]),
        "Inventario": ("vista_inventario", ["Resumen", "Registrar compra", "Contar / merma", "Por reponer", "Movimientos", "Catálogo"]),
        "Clientes": ("vista_clientes", ["Listado", "Agregar", "Ficha / Historial", "Reportes"]),
        "Ajustes": ("vista_ajustes", ["Costos indirectos", "Capacidad de producción", "Comisiones", "Cobranza", "WhatsApp"]),
    }
    for t, (clave, ops) in VISTAS.items():
        DESTINO["titulo"] = t
        for op in ops:
            at.session_state[clave] = op
            at.run()
            err = errores(at)
            print(f"  {t} / {op}:", "OK" if not err else err)

    # Nuevo pedido con la tabla simulada (2 productos)
    import pandas as pd
    _orig_editor = st.data_editor
    def _editor(df, key=None, column_config=None, **kw):
        _orig_editor(df, key=key, column_config=column_config, **kw)
        if key and key.startswith("items_nuevo_"):
            ops = column_config["Producto"]["type_config"]["options"]
            return pd.DataFrame([{"Producto": ops[0], "Cantidad": 2}, {"Producto": ops[1], "Cantidad": 1},
                                 {"Producto": None, "Cantidad": 1}])
        return df
    st.data_editor = _editor
    DESTINO["titulo"] = "Pedidos"; at.session_state["vista_pedidos"] = "Nuevo pedido"; at.run()
    print("métricas con 2 productos:", [(m.label, m.value) for m in at.metric])
    print("avisos:", [w.value[:90] for w in at.warning])
    sel = [x for x in at.selectbox if x.key.startswith("cliente_")][0]
    sel.set_value(sel.options[0] if False else None)
    # elegir el primer cliente por id real
    cid = Cur().execute("SELECT id FROM clientes ORDER BY id LIMIT 1").fetchone()["id"]
    sel.set_value(cid).run()
    btn = [b for b in at.button if b.label == "Guardar pedido"][0]
    print("botón habilitado:", not btn.disabled)
    btn.click().run()
    print("tras guardar:", errores(at) or "OK", [x.value for x in at.success])
    print("métricas tras limpiar:", [(m.label, m.value) for m in at.metric][:2])
    ult = Cur().execute("SELECT p.id, p.estado, count(pi.*) AS n FROM pedidos p JOIN pedido_items pi ON pi.pedido_id=p.id GROUP BY p.id ORDER BY p.id DESC LIMIT 1").fetchone()
    print("último pedido en la transacción:", ult)

    # Inventario → Catálogo: guardar la ficha (nombre, proveedor, precio, mínimo)
    DESTINO["titulo"] = "Inventario"; at.session_state["vista_inventario"] = "Catálogo"; at.run()
    ing = Cur().execute("SELECT * FROM ingredientes WHERE tipo = 'ingrediente' ORDER BY id LIMIT 1").fetchone()
    etiqueta = [o for o in at.selectbox(key="inv_sel_ficha").options if o.startswith(ing["nombre"] + " (#")][0]
    at.selectbox(key="inv_sel_ficha").set_value(etiqueta).run()
    ti = [x for x in at.text_input if x.label == "Nombre"][0]; ti.set_value(ing["nombre"] + " PRUEBA")
    [x for x in at.number_input if x.label.startswith("Precio actual")][0].set_value(float(ing["precio_actual"]) + 1)
    [x for x in at.number_input if x.label.startswith("Stock mínimo")][0].set_value(123.0)
    [b for b in at.button if b.label == "Guardar cambios"][0].click().run()
    print("guardar ficha:", errores(at) or "OK")
    nuevo = Cur().execute("SELECT nombre, precio_actual, stock_minimo FROM ingredientes WHERE id = %s", (ing["id"],)).fetchone()
    hist = Cur().execute("SELECT count(*) AS n FROM historial_precios_ingredientes WHERE ingrediente_id = %s AND abs(precio - %s) < 0.0001",
                         (ing["id"], float(ing["precio_actual"]) + 1)).fetchone()
    print("ficha en base:", nuevo, "| historial con precio nuevo:", hist["n"])
    assert nuevo["nombre"].endswith("PRUEBA") and nuevo["stock_minimo"] == 123.0 and hist["n"] >= 1
    # Guardar de nuevo sin tocar el precio no debe sumar historial
    antes = Cur().execute("SELECT count(*) AS n FROM historial_precios_ingredientes WHERE ingrediente_id = %s", (ing["id"],)).fetchone()["n"]
    [b for b in at.button if b.label == "Guardar cambios"][0].click().run()
    despues = Cur().execute("SELECT count(*) AS n FROM historial_precios_ingredientes WHERE ingrediente_id = %s", (ing["id"],)).fetchone()["n"]
    print("guardar sin cambiar precio, historial:", antes, "->", despues)
    assert antes == despues

    # Por cobrar: marcar incobrable, deshacer, y pago tardío de un incobrable
    def fila(i): return Cur().execute("SELECT estado, pagado, fecha_incobrable, motivo_incobrable FROM pedidos WHERE id = %s", (i,)).fetchone()
    def n_caja(): return Cur().execute("SELECT count(*) AS n FROM movimientos_caja").fetchone()["n"]
    def boton(etq, clave=None): return [b for b in at.button if b.label == etq and (clave is None or b.key == clave)][0]
    def abrir(titulo, **estado):
        """Sesión nueva en una página: tras un st.rerun(), AppTest conserva
        widgets de la pantalla anterior y falla al volver a correr."""
        global at
        DESTINO["titulo"] = titulo
        at = AppTest.from_file(os.path.join(PROY, "app.py"), default_timeout=180)
        at.session_state["usuario"] = {"email": "prueba@x", "id": "1"}
        for k, v in estado.items(): at.session_state[k] = v
        at.run(); assert not errores(at), errores(at)
    import pedidos as mp
    mp.marcar_entregado(ult["id"]); pid = ult["id"]; caja0 = n_caja()
    def marcar():
        abrir("Por cobrar", vista_por_cobrar="Por cobrar")
        at.toggle(key=f"tg_incobrable_{pid}").set_value(True).run()
        at.text_input(key=f"motivo_incobrable_{pid}").set_value("no responde")
        boton("Marcar como incobrable").click().run()
        assert not errores(at), errores(at)
    marcar(); f = fila(pid)
    assert f["fecha_incobrable"] and f["motivo_incobrable"] == "no responde" and f["estado"] == "entregado" and not f["pagado"]
    assert n_caja() == caja0 and pid not in [p["id"] for p in mp.listar_por_cobrar()]
    try: mp.marcar_incobrable(pid); raise SystemExit("dejó marcar dos veces")
    except ValueError: pass
    import clientes as mc
    assert mc.historial_cliente(cid)["cantidad_incobrables"] >= 1
    abrir("Clientes", vista_clientes="Ficha / Historial")
    sc = at.selectbox(key="sel_cliente_ficha")
    nom = Cur().execute("SELECT nombre FROM clientes WHERE id = %s", (cid,)).fetchone()["nombre"]
    sc.set_value([o for o in sc.options if nom in str(o)][0]).run()
    assert any("nunca pagó" in w.value for w in at.warning)
    abrir("Pedidos", **{"vista_pedidos": "Línea de producción", f"exp_pedido_{pid}": True})
    assert any("Incobrable desde" in c.value for c in at.caption)
    abrir("Por cobrar", vista_por_cobrar="Incobrables")
    boton("Volver a Por cobrar", f"btn_desmarcar_{pid}").click().run()
    assert fila(pid)["fecha_incobrable"] is None and pid in [p["id"] for p in mp.listar_por_cobrar()]
    marcar(); mp.registrar_pago(pid, "efectivo"); f = fila(pid)
    assert f["pagado"] and f["fecha_incobrable"] is None and n_caja() == caja0 + 1
    try: mp.marcar_incobrable(pid); raise SystemExit("dejó marcar uno pagado")
    except ValueError: pass
    print("incobrables: OK")

    # WhatsApp: avisos al cambiar estado (envío simulado), sin duplicados,
    # entrega sin pago con datos de transferencia, reenvío y apagado.
    import whatsapp as mw
    ENVIADOS = []
    def _falso_envio(tel, plantilla, params):
        ENVIADOS.append((tel, plantilla, list(params))); return "wamid.prueba"
    mw._enviar_plantilla = _falso_envio; mw.api_configurada = lambda: True
    Cur().execute("UPDATE clientes SET telefono = '9 1111 2222' WHERE id = %s", (cid,))
    rid = Cur().execute("SELECT id FROM recetas WHERE activo ORDER BY id LIMIT 2").fetchall()
    pw = mp.crear_pedido_completo(cid, "2026-12-29", [(rid[0]["id"], 2), (rid[1]["id"], 1)])
    pw = pw["id"] if isinstance(pw, dict) else pw
    mw.guardar_configuracion(True, "Banco Prueba, Cuenta 1, RUT 1-9")
    def paso(estado):
        ELEGIDO.clear(); ELEGIDO[f"linea_tiempo_{pw}"] = estado
        abrir("Pedidos", **{"vista_pedidos": "Línea de producción", f"exp_pedido_{pw}": True})
        ELEGIDO.clear()
    def tipos(): return [e[1] for e in ENVIADOS]
    paso("confirmado")
    tel, pl, prm = ENVIADOS[-1]
    assert tel == "+56911112222" and pl == "pedido_confirmado", ENVIADOS
    assert prm[1] == str(pw) and prm[2] == "martes 29 de diciembre" and ", " in prm[3] and prm[4].startswith("$"), prm
    print("  confirmado:", prm)
    paso("en_produccion"); assert tipos()[-1] == "pedido_en_horno" and ENVIADOS[-1][2] == [str(pw)]
    paso("confirmado"); paso("en_produccion")   # volver atrás y avanzar: sin repetir
    assert tipos().count("pedido_confirmado") == 1 and tipos().count("pedido_en_horno") == 1, tipos()
    paso("listo"); assert tipos()[-1] == "pedido_listo"
    # Entregar sin pago desde el formulario
    ELEGIDO[f"linea_tiempo_{pw}"] = "entregado"
    abrir("Pedidos", **{"vista_pedidos": "Línea de producción", f"exp_pedido_{pw}": True})
    ELEGIDO.clear()
    [b for b in at.button if b.label == "Marcar entregado"][0].click().run()
    assert not errores(at), errores(at)
    assert tipos()[-1] == "pedido_entregado_por_pagar" and ENVIADOS[-1][2][2] == "Banco Prueba, Cuenta 1, RUT 1-9", ENVIADOS[-1]
    # Recordatorio sin datos de pago: falla, queda registrado y se reenvía desde el pedido
    mw.guardar_configuracion(True, "")
    assert mw.enviar_aviso(pw, "recordatorio")["resultado"] == "fallido"
    mw.guardar_configuracion(True, "Banco Prueba, Cuenta 1, RUT 1-9")
    abrir("Pedidos", **{"vista_pedidos": "Línea de producción", f"exp_pedido_{pw}": True})
    [b for b in at.button if b.label == "Reenviar: Recordatorio de pago"][0].click().run()
    assert tipos()[-1] == "recordatorio_pago" and len(ENVIADOS[-1][2]) == 5, ENVIADOS[-1]
    assert mw.enviar_aviso(pw, "recordatorio")["resultado"] == "omitido"   # una sola vez
    # Apagado: no se envía ni se registra nada
    mw.guardar_configuracion(False, "x"); n = len(ENVIADOS)
    assert mw.enviar_aviso(pw, "entregado")["resultado"] == "omitido" and len(ENVIADOS) == n
    reg = Cur().execute("SELECT tipo, estado FROM mensajes_whatsapp WHERE pedido_id = %s ORDER BY id", (pw,)).fetchall()
    print("  registro:", [(x["tipo"], x["estado"]) for x in reg])
    abrir("Ajustes", vista_ajustes="WhatsApp")
    print("whatsapp: OK")
    print("OK: todas las pruebas pasaron")
finally:
    raw.rollback(); raw.close(); print("ROLLBACK")
