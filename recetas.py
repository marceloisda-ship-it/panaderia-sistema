"""
recetas.py
-----------
Gestión de recetas (panes): composición de ingredientes, cálculo
automático de costo, y control de margen de ganancia respecto al
precio de venta.

Concepto clave — el costo final de una receta tiene tres componentes:
    costo_directo    = suma( cantidad_ingrediente * precio_actual_ingrediente )
    costo_indirecto  = costo_luz                          (consumo del programa de esta receta x tarifa, ver costos_indirectos.py)
                      + costo_empaque                      (precio de la bolsa asignada a la receta; si no tiene,
                                                            el costo_empaque_unidad fijo de costos_indirectos.py)
                      + costo_mano_obra                     (tiempo de esta receta x tu valor hora)
    costo_total      = costo_directo + costo_indirecto
    margen_real      = (precio_venta - costo_total) / precio_venta

El costo de luz y el de mano de obra son propios de cada receta, pero se
prorratean distinto porque cada pan se hornea en su propia panificadora:
- Luz: consumo del programa de esa receta (`consumo_kwh_programa`, kWh) x
  tarifa (x factor de descuento solo si no es un consumo medido,
  `consumo_kwh_medido`) — NO se divide por `unidades_por_lote`, porque cada pan gasta su
  propio ciclo completo de energía sin importar cuántos se preparen juntos.
- Mano de obra: tiempo activo para dejar lista una sesión de preparación
  (`tiempo_preparacion_min`) dividido por cuántos panes rinde esa sesión
  (`unidades_por_lote`) — ese tiempo sí se comparte entre los panes,
  porque preparas varias panificadoras a la vez en la misma sesión.

Si margen_real < margen_objetivo, la receta queda marcada como
"bajo margen" en los reportes, para que sea fácil detectar cuándo
un pan dejó de ser rentable por la subida de algún insumo o de los
costos indirectos.
"""

from db import conectar, cache_lectura
import costos_indirectos


def crear_receta(nombre: str, precio_venta: float, margen_objetivo: float = 0.4,
                  notas: str | None = None, tiempo_preparacion_min: float = 0.0,
                  unidades_por_lote: int = 1, consumo_kwh_programa: float = 0.0,
                  consumo_kwh_medido: bool = False) -> int:
    """Crea una nueva receta (sin ingredientes todavía) y retorna su id."""
    if precio_venta < 0:
        raise ValueError("El precio de venta no puede ser negativo")
    if not (0 <= margen_objetivo < 1):
        raise ValueError("El margen objetivo debe ser un valor entre 0 y 1 (ej. 0.4 = 40%)")
    if tiempo_preparacion_min < 0:
        raise ValueError("El tiempo de preparación no puede ser negativo")
    if unidades_por_lote < 1:
        raise ValueError("Las unidades por lote deben ser al menos 1")
    if consumo_kwh_programa < 0:
        raise ValueError("El consumo del programa no puede ser negativo")

    conn = conectar()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO recetas (nombre, precio_venta, margen_objetivo, notas,
                                     tiempo_preparacion_min, unidades_por_lote, consumo_kwh_programa,
                                     consumo_kwh_medido)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (nombre, precio_venta, margen_objetivo, notas, tiempo_preparacion_min,
             unidades_por_lote, consumo_kwh_programa, bool(consumo_kwh_medido)),
        )
        receta_id = cursor.fetchone()["id"]
        conn.commit()
        return receta_id
    finally:
        conn.close()


def actualizar_mano_obra(receta_id: int, tiempo_preparacion_min: float, unidades_por_lote: int) -> None:
    """Actualiza cuánto tiempo toma preparar un lote de esta receta y cuántas
    unidades rinde ese lote (base del costo de mano de obra de la receta)."""
    if tiempo_preparacion_min < 0:
        raise ValueError("El tiempo de preparación no puede ser negativo")
    if unidades_por_lote < 1:
        raise ValueError("Las unidades por lote deben ser al menos 1")

    conn = conectar()
    try:
        conn.execute(
            "UPDATE recetas SET tiempo_preparacion_min = %s, unidades_por_lote = %s WHERE id = %s",
            (tiempo_preparacion_min, unidades_por_lote, receta_id),
        )
        conn.commit()
    finally:
        conn.close()


def actualizar_luz(receta_id: int, consumo_kwh_programa: float, medido: bool = False) -> None:
    """Actualiza cuánto consume (en kWh) el programa de la máquina de pan
    que usa esta receta (base del costo de luz propio de la receta).
    `medido=True`: el valor viene de un medidor y se usa tal cual; si no,
    es el teórico de la máquina y se le aplica el factor de descuento."""
    if consumo_kwh_programa < 0:
        raise ValueError("El consumo del programa no puede ser negativo")

    conn = conectar()
    try:
        conn.execute(
            "UPDATE recetas SET consumo_kwh_programa = %s, consumo_kwh_medido = %s WHERE id = %s",
            (consumo_kwh_programa, bool(medido), receta_id),
        )
        conn.commit()
    finally:
        conn.close()


def actualizar_empaque(receta_id: int, ingrediente_id: int | None) -> None:
    """Asigna la bolsa (un insumo de categoría 'empaque', en 'unidad')
    que usa esta receta, 1 por unidad vendida; su precio pasa a ser el costo
    de empaque de la receta y se descuenta del stock con cada pedido. Con
    None se quita y vuelve a aplicar el empaque fijo de Costos indirectos."""
    conn = conectar()
    try:
        cursor = conn.cursor()
        if ingrediente_id is not None:
            cursor.execute(
                "SELECT unidad_base, tipo, categoria FROM ingredientes WHERE id = %s", (ingrediente_id,)
            )
            fila = cursor.fetchone()
            if fila is None:
                raise ValueError(f"No existe un ingrediente con id {ingrediente_id}")
            if fila["tipo"] != "insumo" or fila["categoria"] != "empaque":
                raise ValueError("El empaque debe ser un insumo de categoría 'empaque' (se configura en Stock → Configurar)")
            if fila["unidad_base"] != "unidad":
                raise ValueError("El empaque debe estar en 'unidad' (se usa 1 por pan vendido)")
        cursor.execute(
            "UPDATE recetas SET empaque_ingrediente_id = %s WHERE id = %s",
            (ingrediente_id, receta_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def agregar_ingrediente_a_receta(receta_id: int, ingrediente_id: int, cantidad: float) -> None:
    """Agrega (o actualiza, si ya existía) un ingrediente dentro de una receta.

    `cantidad` debe estar en la unidad_base del ingrediente (gr, ml o unidad).
    """
    if cantidad <= 0:
        raise ValueError("La cantidad debe ser mayor a 0")

    conn = conectar()
    try:
        conn.execute(
            """INSERT INTO receta_ingredientes (receta_id, ingrediente_id, cantidad)
               VALUES (%s, %s, %s)
               ON CONFLICT (receta_id, ingrediente_id)
               DO UPDATE SET cantidad = excluded.cantidad""",
            (receta_id, ingrediente_id, cantidad),
        )
        conn.commit()
    finally:
        conn.close()


def quitar_ingrediente_de_receta(receta_id: int, ingrediente_id: int) -> None:
    """Quita un ingrediente de una receta."""
    conn = conectar()
    try:
        conn.execute(
            "DELETE FROM receta_ingredientes WHERE receta_id = %s AND ingrediente_id = %s",
            (receta_id, ingrediente_id),
        )
        conn.commit()
    finally:
        conn.close()


def _obtener_receta(conn, receta_id: int) -> dict:
    fila = conn.execute(
        """SELECT r.*, e.nombre AS empaque_nombre, e.precio_actual AS empaque_precio
           FROM recetas r
           LEFT JOIN ingredientes e ON e.id = r.empaque_ingrediente_id
           WHERE r.id = %s""",
        (receta_id,),
    ).fetchone()
    if fila is None:
        raise ValueError(f"No existe una receta con id {receta_id}")
    return dict(fila)


def _calcular_costo(receta: dict, filas_ingredientes: list, config: dict) -> dict:
    """Cálculo puro (sin acceso a datos) del costo/margen de una receta a
    partir de sus filas de ingredientes y la configuración de costos
    indirectos ya traídas. Separado de `detalle_receta`/`listar_recetas`
    para poder traer los datos de a una receta (lookup individual) o de
    todas de una vez (listado, evitando N+1 contra Supabase)."""
    ingredientes = []
    costo_directo = 0.0
    for f in filas_ingredientes:
        subtotal = f["cantidad"] * f["precio_actual"]
        costo_directo += subtotal
        ingredientes.append({
            "nombre": f["nombre"],
            "cantidad": f["cantidad"],
            "unidad_base": f["unidad_base"],
            "precio_unitario": f["precio_actual"],
            "subtotal": round(subtotal, 2),
        })

    # La luz NO se divide por unidades_por_lote: cada pan se hornea en su
    # propia panificadora con su propio ciclo completo, así que el
    # consumo eléctrico no se abarata por preparar varios panes en la
    # misma sesión de trabajo (a diferencia de la mano de obra, que sí
    # se reparte porque el tiempo activo de preparación es compartido).
    # Un consumo medido con medidor ya es el real: el factor de descuento
    # solo corrige el teórico (potencia nominal x tiempo) de la máquina.
    medido = bool(receta.get("consumo_kwh_medido"))
    factor_luz = 1.0 if medido else config["factor_descuento_luz"]
    costo_indirecto_luz = (
        receta["consumo_kwh_programa"] * config["tarifa_electrica_kwh"] * factor_luz
    )
    # Con bolsa asignada manda su precio (una bolsa plástica y una de papel
    # no cuestan lo mismo); sin bolsa, el empaque fijo de la configuración.
    if receta.get("empaque_ingrediente_id") is not None:
        costo_empaque = receta["empaque_precio"]
    else:
        costo_empaque = config["costo_empaque_unidad"]
    costo_mano_obra = (
        receta["tiempo_preparacion_min"] / 60 * config["valor_hora_mano_obra"]
        / receta["unidades_por_lote"]
    )
    costo_total = costo_directo + costo_indirecto_luz + costo_empaque + costo_mano_obra

    precio_venta = receta["precio_venta"]
    if precio_venta > 0:
        margen_real = (precio_venta - costo_total) / precio_venta
    else:
        margen_real = 0.0

    return {
        "id": receta["id"],
        "nombre": receta["nombre"],
        "precio_venta": precio_venta,
        "margen_objetivo": receta["margen_objetivo"],
        "activo": bool(receta["activo"]),
        "notas": receta["notas"],
        "tiempo_preparacion_min": receta["tiempo_preparacion_min"],
        "unidades_por_lote": receta["unidades_por_lote"],
        "consumo_kwh_programa": receta["consumo_kwh_programa"],
        "consumo_kwh_medido": medido,
        "empaque_ingrediente_id": receta.get("empaque_ingrediente_id"),
        "empaque_nombre": receta.get("empaque_nombre"),
        "ingredientes": ingredientes,
        "costo_directo": round(costo_directo, 2),
        "costo_indirecto_luz": round(costo_indirecto_luz, 2),
        "costo_empaque": round(costo_empaque, 2),
        "costo_mano_obra": round(costo_mano_obra, 2),
        "costo_total": round(costo_total, 2),
        "ganancia": round(precio_venta - costo_total, 2),
        "margen_real": round(margen_real, 4),
        "bajo_margen": margen_real < receta["margen_objetivo"],
    }


@cache_lectura
def detalle_receta(receta_id: int) -> dict:
    """Retorna el detalle completo de una receta: datos generales,
    lista de ingredientes, desglose de costo directo e indirecto,
    costo total, margen real y si está por debajo del margen objetivo."""
    conn = conectar()
    try:
        receta = _obtener_receta(conn, receta_id)

        filas = conn.execute(
            """SELECT i.nombre, i.unidad_base, i.precio_actual, ri.cantidad
               FROM receta_ingredientes ri
               JOIN ingredientes i ON i.id = ri.ingrediente_id
               WHERE ri.receta_id = %s
               ORDER BY i.nombre ASC""",
            (receta_id,),
        ).fetchall()
    finally:
        conn.close()

    config = costos_indirectos.obtener_configuracion()
    return _calcular_costo(receta, filas, config)


@cache_lectura
def listar_recetas(solo_activas: bool = True) -> list[dict]:
    """Retorna todas las recetas con su costo y margen ya calculados.
    Útil para el reporte general de rentabilidad.

    Trae las recetas y sus ingredientes en 2 consultas (no 1 por receta) y
    reutiliza una sola conexión — con SQLite local esto no importaba, pero
    contra Supabase cada conexión de más suma latencia de red real."""
    query = """SELECT r.*, e.nombre AS empaque_nombre, e.precio_actual AS empaque_precio
               FROM recetas r
               LEFT JOIN ingredientes e ON e.id = r.empaque_ingrediente_id"""
    if solo_activas:
        query += " WHERE r.activo = TRUE"
    query += " ORDER BY r.nombre ASC"

    conn = conectar()
    try:
        recetas = [dict(f) for f in conn.execute(query).fetchall()]
        ids = [r["id"] for r in recetas]

        ingredientes_por_receta = {rid: [] for rid in ids}
        if ids:
            filas = conn.execute(
                """SELECT ri.receta_id, i.nombre, i.unidad_base, i.precio_actual, ri.cantidad
                   FROM receta_ingredientes ri
                   JOIN ingredientes i ON i.id = ri.ingrediente_id
                   WHERE ri.receta_id = ANY(%s)
                   ORDER BY i.nombre ASC""",
                (ids,),
            ).fetchall()
            for f in filas:
                ingredientes_por_receta[f["receta_id"]].append(f)
    finally:
        conn.close()

    config = costos_indirectos.obtener_configuracion()
    return [_calcular_costo(r, ingredientes_por_receta[r["id"]], config) for r in recetas]


@cache_lectura
def listar_recetas_resumen(solo_activas: bool = False) -> list[dict]:
    """Retorna solo id y nombre de cada receta, sin calcular costo/margen.

    Pensada para selectores/desplegables (ej. elegir una receta en un
    formulario), que no necesitan el costeo completo. `listar_recetas()`
    trae ingredientes y hace el cálculo de costo de cada receta — correcto
    para el reporte de rentabilidad, pero muy caro para solo mostrar
    nombres en un `st.selectbox` (cada connect/query de más contra Supabase
    suma latencia real de red)."""
    query = "SELECT id, nombre FROM recetas"
    if solo_activas:
        query += " WHERE activo = TRUE"
    query += " ORDER BY nombre ASC"

    conn = conectar()
    try:
        return [dict(f) for f in conn.execute(query).fetchall()]
    finally:
        conn.close()


def actualizar_precio_venta(receta_id: int, nuevo_precio: float) -> None:
    """Actualiza el precio de venta de una receta."""
    if nuevo_precio < 0:
        raise ValueError("El precio de venta no puede ser negativo")
    conn = conectar()
    try:
        conn.execute("UPDATE recetas SET precio_venta = %s WHERE id = %s", (nuevo_precio, receta_id))
        conn.commit()
    finally:
        conn.close()


def actualizar_margen_objetivo(receta_id: int, nuevo_margen: float) -> None:
    """Actualiza el margen de ganancia objetivo (ej. 0.35 = 35%) de una receta."""
    if not (0 <= nuevo_margen < 1):
        raise ValueError("El margen debe ser un valor entre 0 y 1 (ej. 0.4 = 40%)")
    conn = conectar()
    try:
        conn.execute("UPDATE recetas SET margen_objetivo = %s WHERE id = %s", (nuevo_margen, receta_id))
        conn.commit()
    finally:
        conn.close()


@cache_lectura
def datos_para_pedidos() -> dict:
    """Lo que necesita la pantalla de pedidos para calcular, sin ir a la
    base en cada cambio, el total, la capacidad y los faltantes de un
    pedido que se está armando:
      - "recetas": [{id, nombre, precio_venta, tiempo_preparacion_min,
        unidades_por_lote, activo}]
      - "consumo": {receta_id: {ingrediente_id: cantidad por unidad}},
        incluida la bolsa (1 por pan) si la receta tiene empaque."""
    conn = conectar()
    try:
        recetas = [dict(f) for f in conn.execute(
            """SELECT id, nombre, precio_venta, tiempo_preparacion_min, unidades_por_lote,
                      activo, empaque_ingrediente_id
               FROM recetas ORDER BY nombre ASC"""
        ).fetchall()]
        filas = conn.execute(
            "SELECT receta_id, ingrediente_id, cantidad FROM receta_ingredientes"
        ).fetchall()
    finally:
        conn.close()

    consumo: dict[int, dict[int, float]] = {r["id"]: {} for r in recetas}
    for f in filas:
        if f["receta_id"] in consumo:
            consumo[f["receta_id"]][f["ingrediente_id"]] = float(f["cantidad"])
    for r in recetas:
        emp = r.pop("empaque_ingrediente_id")
        if emp is not None:
            consumo[r["id"]][emp] = consumo[r["id"]].get(emp, 0.0) + 1.0
    return {"recetas": recetas, "consumo": consumo}

