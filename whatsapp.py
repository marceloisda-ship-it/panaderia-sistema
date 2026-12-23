"""
whatsapp.py
-----------
Avisos automáticos al cliente por WhatsApp (Meta Cloud API) cuando el
usuario cambia el estado de un pedido. Ver docs/manual.md → Etapa 5.

Se envía desde el número del emprendimiento, que quedó SOLO para avisos
(nadie lee lo que los clientes respondan ahí). Siempre con plantillas
aprobadas por Meta (categoría Servicio, idioma Spanish = "es"), con
estas variables en este orden:

    pedido_confirmado           {{1}} nombre {{2}} n° {{3}} fecha {{4}} productos {{5}} total
    pedido_en_horno             {{1}} n°
    pedido_listo                {{1}} n°
    pedido_entregado            {{1}} nombre                      (entregado y pagado)
    pedido_entregado_por_pagar  {{1}} nombre {{2}} total {{3}} datos de pago
    recordatorio_pago           {{1}} nombre {{2}} n° {{3}} fecha {{4}} total {{5}} datos de pago

Reglas: un mismo aviso no se manda dos veces con éxito al mismo pedido
(si el pedido vuelve atrás y avanza otra vez, no se repite); un fallo no
impide el cambio de estado y queda registrado en `mensajes_whatsapp`
para reenviarlo; cancelados e incobrables no reciben avisos. Todo se
apaga con el interruptor de Ajustes → WhatsApp (`configuracion_whatsapp`).

Credenciales en los Secrets de Streamlit, sección [whatsapp]:
    phone_number_id = "..."  (Phone Number ID de Meta, no el número en sí)
    access_token    = "..."  (token permanente)
    api_version     = "v21.0"  (opcional)
"""

import re
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import quote

import requests
import streamlit as st

from db import conectar, cache_lectura
import pedidos as mod_pedidos

# Plantilla → cómo se muestra en la app.
PLANTILLAS = {
    "pedido_confirmado": "Pedido confirmado",
    "pedido_en_horno": "En el horno",
    "pedido_listo": "Pedido listo",
    "pedido_entregado": "Entregado (gracias)",
    "pedido_entregado_por_pagar": "Entregado sin pagar (gracias + cobro)",
    "recordatorio_pago": "Recordatorio de pago",
}
# Momento del pedido que dispara cada aviso (estado al que se pasa).
MOMENTOS = ("confirmado", "en_produccion", "listo", "entregado", "recordatorio")
_MOMENTO_DE_PLANTILLA = {
    "pedido_confirmado": "confirmado", "pedido_en_horno": "en_produccion",
    "pedido_listo": "listo", "pedido_entregado": "entregado",
    "pedido_entregado_por_pagar": "entregado", "recordatorio_pago": "recordatorio",
}

_API_VERSION_POR_DEFECTO = "v21.0"


class ErrorEnvioWhatsapp(Exception):
    """Envío fallido (teléfono inválido, credenciales mal configuradas,
    plantilla no aprobada, error de la Cloud API, etc.). El mensaje
    queda en español y listo para mostrarlo tal cual en la UI."""


def normalizar_telefono(telefono: str | None) -> str:
    """Convierte un teléfono chileno tipeado de cualquier forma común
    (con o sin +56, con espacios o guiones, con o sin el 9 inicial del
    celular) a formato E.164: +569XXXXXXXX.

    Lanza ValueError si no queda un celular chileno válido (9 dígitos:
    un 9 seguido de 8 dígitos, sin contar el 56)."""
    if not telefono or not telefono.strip():
        raise ValueError("El cliente no tiene teléfono registrado")

    digitos = re.sub(r"\D", "", telefono)

    if digitos.startswith("56") and len(digitos) == 11:
        celular = digitos[2:]
    else:
        celular = digitos.lstrip("0")

    if not re.fullmatch(r"9\d{8}", celular):
        raise ValueError(
            f"El teléfono '{telefono}' no parece un celular chileno válido "
            f"(se interpretó como '{celular}', sin contar +56)"
        )

    return f"+56{celular}"


def _formato_pesos(monto: float) -> str:
    return f"${monto:,.0f}".replace(",", ".")


def _bloque_items(items: list[dict]) -> str:
    """"2 Pan Blanco, 1 Queque". En una sola línea: Meta rechaza variables
    de plantilla con saltos de línea, tabs o más de 4 espacios seguidos."""
    return ", ".join(f"{item['cantidad']} {item['nombre']}" for item in items)


def _limpiar_parametro(texto: str) -> str:
    """Deja una variable de plantilla como la acepta Meta: sin saltos de
    línea ni tabs, sin espacios repetidos y nunca vacía."""
    limpio = re.sub(r"\s+", " ", str(texto)).strip()
    return limpio or "-"


_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre")


def _fecha_legible(fecha_iso: str) -> str:
    """"lunes 29 de diciembre" (sin depender del idioma del servidor)."""
    f = datetime.strptime(fecha_iso[:10], "%Y-%m-%d")
    return f"{_DIAS[f.weekday()]} {f.day} de {_MESES[f.month - 1]}"


def enlace_chat(telefono: str | None, texto: str) -> str | None:
    """Enlace wa.me que abre el chat del cliente con `texto` ya escrito,
    para mandarlo a mano desde el WhatsApp del negocio (no usa la Cloud
    API: funciona sin credenciales ni plantillas aprobadas). Retorna None
    si el teléfono falta o no es un celular chileno válido."""
    try:
        telefono_e164 = normalizar_telefono(telefono)
    except ValueError:
        return None
    return f"https://wa.me/{telefono_e164.lstrip('+')}?text={quote(texto)}"


def api_configurada() -> bool:
    """True si están cargadas las credenciales de la Cloud API. Mientras
    no lo estén, la app no intenta envíos automáticos (fallarían todos)."""
    try:
        _credenciales()
        return True
    except ErrorEnvioWhatsapp:
        return False


def _credenciales() -> tuple[str, str, str]:
    cfg = st.secrets.get("whatsapp")
    if not cfg or not cfg.get("phone_number_id") or not cfg.get("access_token"):
        raise ErrorEnvioWhatsapp(
            "Faltan las credenciales de WhatsApp en .streamlit/secrets.toml "
            "(sección [whatsapp]: phone_number_id y access_token)"
        )
    return cfg["phone_number_id"], cfg["access_token"], cfg.get("api_version", _API_VERSION_POR_DEFECTO)


def _enviar_plantilla(telefono_e164: str, nombre_plantilla: str, parametros: list[str]) -> str:
    """Llama a la Cloud API con un mensaje de plantilla. Retorna el id
    del mensaje (wamid) si Meta lo aceptó. Lanza ErrorEnvioWhatsapp con
    un detalle legible si falla (credenciales, plantilla, número, red)."""
    phone_number_id, access_token, api_version = _credenciales()

    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": telefono_e164.lstrip("+"),
        "type": "template",
        "template": {
            "name": nombre_plantilla,
            "language": {"code": "es"},
            "components": [] if not parametros else [{
                "type": "body",
                "parameters": [{"type": "text", "text": _limpiar_parametro(p)} for p in parametros],
            }],
        },
    }

    try:
        respuesta = requests.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            json=payload,
            timeout=15,
        )
    except requests.RequestException as e:
        raise ErrorEnvioWhatsapp(f"No se pudo conectar con WhatsApp: {e}") from e

    cuerpo = {}
    if respuesta.content:
        try:
            cuerpo = respuesta.json()
        except ValueError:
            pass

    if respuesta.status_code >= 400:
        detalle = cuerpo.get("error", {}).get("message", respuesta.text or f"HTTP {respuesta.status_code}")
        raise ErrorEnvioWhatsapp(f"WhatsApp rechazó el mensaje: {detalle}")

    try:
        return cuerpo["messages"][0]["id"]
    except (KeyError, IndexError, TypeError):
        return ""


def _ahora_chile() -> str:
    # El servidor de Streamlit Cloud no corre en hora de Chile.
    return datetime.now(ZoneInfo("America/Santiago")).isoformat(timespec="seconds")[:19]


def _registrar_envio(conn, pedido_id: int, tipo: str, telefono: str, estado: str,
                     error: str | None, wamid: str | None = None) -> None:
    conn.execute(
        """INSERT INTO mensajes_whatsapp (pedido_id, tipo, telefono, estado, error, fecha_envio, wamid)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (pedido_id, tipo, telefono, estado, error, _ahora_chile(), wamid or None),
    )


def _enviar_y_registrar(pedido_id: int, tipo: str, telefono: str | None, parametros: list[str]) -> dict:
    """Normaliza el teléfono, envía la plantilla y deja registro en
    mensajes_whatsapp sin importar si salió bien o mal. Si falla
    (teléfono inválido o rechazo de la API), registra el fallo y
    relanza ErrorEnvioWhatsapp para que quien llamó lo muestre en la UI
    — el estado del pedido en sí nunca depende de esto."""
    conn = conectar()
    try:
        try:
            telefono_e164 = normalizar_telefono(telefono)
            wamid = _enviar_plantilla(telefono_e164, tipo, parametros)
        except (ValueError, ErrorEnvioWhatsapp) as e:
            _registrar_envio(conn, pedido_id, tipo, telefono or "(sin teléfono)", "fallido", str(e))
            conn.commit()
            raise ErrorEnvioWhatsapp(str(e)) from e

        _registrar_envio(conn, pedido_id, tipo, telefono_e164, "enviado", None, wamid)
        conn.commit()
        return {"telefono": telefono_e164, "wamid": wamid}
    finally:
        conn.close()


@cache_lectura
def obtener_configuracion() -> dict:
    """Interruptor general y datos de transferencia (Ajustes → WhatsApp)."""
    conn = conectar()
    try:
        fila = conn.execute(
            "SELECT envios_activos, datos_pago FROM configuracion_whatsapp WHERE id = 1"
        ).fetchone()
    finally:
        conn.close()
    if fila is None:
        return {"envios_activos": False, "datos_pago": ""}
    return {"envios_activos": bool(fila["envios_activos"]), "datos_pago": fila["datos_pago"] or ""}


def guardar_configuracion(envios_activos: bool, datos_pago: str) -> None:
    datos_pago = _limpiar_parametro(datos_pago) if (datos_pago or "").strip() else ""
    conn = conectar()
    try:
        conn.execute(
            """INSERT INTO configuracion_whatsapp (id, envios_activos, datos_pago) VALUES (1, %s, %s)
               ON CONFLICT (id) DO UPDATE SET envios_activos = excluded.envios_activos,
                                              datos_pago = excluded.datos_pago""",
            (bool(envios_activos), datos_pago or None),
        )
        conn.commit()
    finally:
        conn.close()


def momento_de_plantilla(plantilla: str) -> str:
    return _MOMENTO_DE_PLANTILLA[plantilla]


def _ya_enviado(pedido_id: int, plantillas: tuple[str, ...]) -> bool:
    conn = conectar()
    try:
        fila = conn.execute(
            """SELECT 1 FROM mensajes_whatsapp
               WHERE pedido_id = %s AND estado = 'enviado' AND tipo = ANY(%s) LIMIT 1""",
            (pedido_id, list(plantillas)),
        ).fetchone()
    finally:
        conn.close()
    return fila is not None


def _omitido(detalle: str, plantilla: str | None = None) -> dict:
    return {"resultado": "omitido", "plantilla": plantilla, "detalle": detalle}


def enviar_aviso(pedido_id: int, momento: str) -> dict:
    """Envía el aviso que corresponde a `momento` (el estado al que acaba
    de pasar el pedido, o 'recordatorio'). Nunca lanza excepciones: retorna
    {"resultado": "enviado" | "fallido" | "omitido", "plantilla", "detalle"}
    para que la interfaz avise sin frenar el cambio de estado.

    'omitido' = no correspondía enviar nada (avisos apagados, sin
    credenciales, ya enviado, pedido cancelado/incobrable, el pedido ya
    no está en ese estado). Solo los envíos intentados quedan registrados."""
    if momento not in MOMENTOS:
        raise ValueError(f"momento debe ser uno de {MOMENTOS}")
    try:
        config = obtener_configuracion()
        if not config["envios_activos"]:
            return _omitido("Los avisos por WhatsApp están apagados (Ajustes → WhatsApp).")
        if not api_configurada():
            return _omitido("Faltan las credenciales de WhatsApp en los Secrets.")

        pedido = mod_pedidos._detalle_pedido_sin_cache(pedido_id)
        if pedido["estado"] == "cancelado" or pedido.get("fecha_incobrable"):
            return _omitido("El pedido está cancelado o es incobrable.")
        estado_esperado = "entregado" if momento == "recordatorio" else momento
        if pedido["estado"] != estado_esperado:
            return _omitido("El pedido ya no está en ese estado: el aviso dejó de corresponder.")

        nombre = (pedido["cliente_nombre"] or "").split()[0] if pedido["cliente_nombre"] else "cliente"
        numero = str(pedido_id)
        total = _formato_pesos(pedido["total"])
        datos_pago = config["datos_pago"]

        if momento == "confirmado":
            plantilla, grupo = "pedido_confirmado", ("pedido_confirmado",)
            parametros = [nombre, numero, _fecha_legible(pedido["fecha_entrega"]),
                          _bloque_items(pedido["items"]), total]
        elif momento == "en_produccion":
            plantilla, grupo, parametros = "pedido_en_horno", ("pedido_en_horno",), [numero]
        elif momento == "listo":
            plantilla, grupo, parametros = "pedido_listo", ("pedido_listo",), [numero]
        elif momento == "entregado":
            grupo = ("pedido_entregado", "pedido_entregado_por_pagar")
            if pedido["pagado"]:
                plantilla, parametros = "pedido_entregado", [nombre]
            else:
                plantilla, parametros = "pedido_entregado_por_pagar", [nombre, total, datos_pago]
        else:  # recordatorio
            if pedido["pagado"]:
                return _omitido("El pedido ya está pagado.", "recordatorio_pago")
            plantilla, grupo = "recordatorio_pago", ("recordatorio_pago",)
            fecha = pedido.get("fecha_entregado") or pedido["fecha_entrega"]
            parametros = [nombre, numero, _fecha_legible(fecha), total, datos_pago]

        if momento in ("confirmado",) and not pedido["items"]:
            return _omitido("El pedido no tiene productos.", plantilla)
        if _ya_enviado(pedido_id, grupo):
            return _omitido("Este aviso ya se le envió al cliente.", plantilla)

        if plantilla in ("pedido_entregado_por_pagar", "recordatorio_pago") and not datos_pago:
            conn = conectar()
            try:
                detalle = "Faltan los datos de transferencia (Ajustes → WhatsApp)."
                _registrar_envio(conn, pedido_id, plantilla, pedido["cliente_telefono"] or "(sin teléfono)",
                                 "fallido", detalle)
                conn.commit()
            finally:
                conn.close()
            return {"resultado": "fallido", "plantilla": plantilla, "detalle": detalle}

        try:
            _enviar_y_registrar(pedido_id, plantilla, pedido["cliente_telefono"], parametros)
        except ErrorEnvioWhatsapp as e:
            return {"resultado": "fallido", "plantilla": plantilla, "detalle": str(e)}
        return {"resultado": "enviado", "plantilla": plantilla, "detalle": ""}
    except Exception as e:  # nunca romper el cambio de estado por un aviso
        return {"resultado": "fallido", "plantilla": None, "detalle": f"Error inesperado: {e}"}


@cache_lectura
def historial_mensajes(pedido_id: int) -> list[dict]:
    """Mensajes de WhatsApp enviados (o intentados) para un pedido,
    más reciente primero. Para mostrar en el detalle del pedido y
    evitar reenvíos a ciegas."""
    conn = conectar()
    try:
        filas = conn.execute(
            """SELECT tipo, telefono, estado, error, fecha_envio
               FROM mensajes_whatsapp
               WHERE pedido_id = %s
               ORDER BY fecha_envio DESC, id DESC""",
            (pedido_id,),
        ).fetchall()
        return [dict(f) for f in filas]
    finally:
        conn.close()
