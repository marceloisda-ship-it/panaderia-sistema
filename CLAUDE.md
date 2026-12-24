# Contexto para retomar (panadería — versión nube)

Léelo junto con `docs/manual.md` (bitácora y hoja de ruta). Este archivo solo
resume dónde quedó la última sesión y lo que no es obvio en el código.
Última actualización: 2026-12-24.

## Cómo es el proyecto
- App Streamlit en español para una panadería; base en **Supabase**
  (Postgres), despliegue en **Streamlit Community Cloud** desde la rama
  **`migracion-nube`** (no `main`). Cada push a esa rama actualiza la app.
- La lógica está en módulos (`stock.py`, `pedidos.py`, `recetas.py`, …);
  `app.py` es solo interfaz.
- Responde y escribe en español.

## Dónde quedamos (2026-12-23)
- **WhatsApp (Etapa 5)**: conexión con Meta lista (número del
  emprendimiento solo para avisos, token en Secrets), 6 plantillas en
  revisión y envíos programados (esquema v8, ya aplicado), **apagados**
  hasta que el usuario los active en Ajustes → WhatsApp con sus datos de
  transferencia. Requiere "Reboot app". Falta: recordatorio diario a los 7
  días (GitHub Actions; el repo es público: sin datos de clientes en los
  registros). Detalle en docs/manual.md → Etapa 5.
  **Al retomar:** el usuario avisa cuando Meta active las plantillas;
  entonces activa el interruptor y probamos con un pedido a su número
  personal (si falla, ver "📲 Avisos por WhatsApp" en el pedido). Le
  quedaron pendientes: Reboot app, Ajustes → Cobranza a 7 días y cargar
  los datos de transferencia.
  2026-12-24: el usuario probó con un pedido y la conexión funciona: Meta
  respondió #132001 ("Template name does not exist in the translation")
  porque las 6 plantillas seguían "En revisión" (cuenta sana, sin avisos).
  Se le recomendó apagar los avisos hasta que estén "Activa"; si el 25 en
  la tarde siguen en revisión, escribir al soporte de Meta.
- **Pedidos incobrables** (esquema v7, columnas ya aplicadas en la base):
  pestaña Incobrables en Por cobrar. Probado por el usuario, funciona.
- **Esquema v6** (`recetas.consumo_kwh_medido`). Columna y datos ya
  aplicados en la base; el usuario debe hacer "Reboot app" en Streamlit
  Cloud si aún no lo hizo. Respaldo previo: `../respaldos_supabase/2026-12-11_1904`.
- **Rediseño de interfaz terminado** (3 entregas: menú por grupos con
  `st.navigation` y diccionario `PAGINAS` al final de `app.py`, página
  Ajustes, tema en `.streamlit/config.toml`; Nuevo pedido en una pantalla;
  página **Inventario** de 6 pestañas). El usuario probó las entregas 1 y 2
  sin observaciones; **falta su visto bueno de Inventario**.
- **Velocidad**: el sidebar muestra `⏱ s · consultas`. Con sus números
  se hicieron 3 arreglos (lecturas en autocommit, pedidos+ítems en 1
  consulta, faltantes de un pedido en 1 consulta en vez de ~30). Cada
  consulta cuesta ~0,19 s de red (Streamlit Cloud ↔ São Paulo). Falta
  que el usuario confirme los tiempos nuevos. Si sigue lento: invalidar
  el caché por tema, o mover la base a EE.UU. (ver bitácora).
- **Luz medida**: queque y los 4 pan de pascua = 0,29 kWh medido. El
  usuario irá midiendo los panes; con la primera medición de un pan,
  revisar si el factor de descuento (55 %) para los no medidos está corto.
- Siguiente: anticipar faltantes de la semana (último ítem de la Etapa 4).

## Decisiones tomadas (no re-preguntar)
- **Ingrediente** = solo lo que lleva el pan. **Insumo** = todo lo demás
  (`categoria`: empaque, papel, proteccion, limpieza, otro). Las bolsas
  son insumos de categoría `empaque`, unidad `unidad`; cada modelo
  (papel, plástica) es un ítem. Las recetas ofrecen solo ingredientes
  para la fórmula y solo empaques para la bolsa. (Corregido 2026-11-17
  tras feedback: en la v4 "insumo" era una etiqueta sin categorías.)
- Compras del stock **no** generan gasto en Caja: el usuario registra la
  compra completa en Caja y prorratea a mano el precio por gr/ml; en Stock
  ingresa el precio de cada formato.
- Cada receta puede tener su bolsa (`recetas.empaque_ingrediente_id`); su
  precio reemplaza al empaque fijo ($150) de Costos indirectos. Sin bolsa
  asignada se usa el fijo.
- Descuento al pasar a `en_produccion` (cantidad de receta × cantidad del
  ítem + 1 bolsa por pan), una sola vez por pedido; se devuelve si vuelve
  a recibido/confirmado o se elimina el pedido; **cancelar no devuelve**.
  Se permite stock negativo. El aviso de faltantes no bloquea.
- La cantidad por ingrediente en recetas es **por unidad (un pan)**.
- Luz por receta: si el usuario la midió con medidor se marca
  `consumo_kwh_medido` y no se aplica el factor de descuento (2026-12-11).
  Primera medición: queque/pan de pascua 0,29 kWh por pan; el resto los
  irá midiendo y cargando él en Recetas → Detalle.
- Incobrable es una marca de pago (`pedidos.fecha_incobrable`), no un
  estado, y no genera gasto en Caja: el ingreso nunca se registró.
- Insumos que no son empaque (papel mantequilla, guantes, limpieza) **no**
  se descuentan por pan: no son el centro del negocio; se controlan solo
  con compras, conteo y merma. (Decidido 2026-12-11.)

## Pendiente
- Anticipar faltantes según los pedidos confirmados de la semana (docs/manual.md,
  Etapa 4).
- Etapa 3 (3 panificadoras): falta que el usuario responda si las
  máquinas son iguales (3 tandas en paralelo) o distintas.
- Etapa 6 (Google Calendar) es independiente; Etapa 5 (WhatsApp) bloqueada
  en Meta. Ver docs/manual.md.

## Trampas conocidas
- Cambios de esquema: subir `VERSION_ESQUEMA` en `db.py` **y** reiniciar
  la app en Streamlit Cloud ("Reboot app"); recargar código no basta.
  También si `app.py` usa funciones nuevas de un módulo: sin reinicio
  puede dar "module has no attribute" (pasó el 2026-12-14).
- Respaldar antes de migrar (`py respaldo_supabase.py <secrets.toml> .`
  desde `../respaldos_supabase/`; si no conecta, probar otra red) y ensayar el SQL en `BEGIN … ROLLBACK`.
- En el PC de desarrollo psycopg2 sigue bloqueado (Control de aplicaciones
  de Windows), pero desde 2026-12-11 pandas carga y la red llega a
  Supabase: `py -X utf8 pruebas/prueba_app_rollback.py <proyecto>
  ../respaldos_supabase` corre la app completa con AppTest contra la base
  real (pg8000) y todo se deshace con ROLLBACK. Úsalo antes de cada push.
- Git: si dice "gitfile does not point to a valid repository", cambió el
  nombre de usuario de Windows; reescribir las rutas en `.git` de este
  worktree y en `../panaderia_sistema/.git/worktrees/panaderia_sistema-nube/gitdir`.
- `.streamlit/secrets.toml` (cadena de conexión) no está en git: en otro
  dispositivo hay que copiarlo aparte o usar los "Secrets" de Streamlit.
