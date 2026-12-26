# Auditoría UI/UX — NequiPay POS (especificación para Ola 2)

Fecha: 2026-12-26. Revisión estática del árbol de trabajo (con cambios sin commit). Las líneas citadas pueden moverse si otro agente edita esos archivos. No se ejecutó la app ni se probó en Windows 7 ni en un teléfono.

Prefijos usados:
- `WEB/` = `deliverables/client_win7/web_pos/`
- `CFG` = `deliverables/android_app/app/src/main/java/com/nequipos/agent/ui/ConfigActivity.kt`
- `SVC` = `deliverables/android_app/app/src/main/java/com/nequipos/agent/service/AgentForegroundService.kt`
- `GUI` = `deliverables/server/app/presentation/server_gui.py`

## 0. Correcciones al encargo (ya resuelto o distinto en disco)

No rehacer esto en Ola 2:

| Supuesto | Estado real |
|---|---|
| Web muestra "Último pago recibido" | Ya dice "Último aviso de pago" (`WEB/index.html:61`, `WEB/app.js:258`) y hay aclaración en `index.html:82`. |
| `MANUAL_TEST` no se distingue | Ya hay banner ámbar "PRUEBA · No es un pago" (`app.js:256-258`, `styles.css:187-194`). Falta reforzarlo (C1). |
| DOM XSS por `innerHTML` | No hay XSS hoy: los datos externos van por `textContent` (`app.js:68-74`); `innerHTML` solo recibe cadenas fijas o vacías (`app.js:294,296,319,364,393,436,704,706`). Mantener la regla. |
| Sin reconciliación al reconectar | El `connect` ya recarga el día (`app.js:139-145`). Faltan 401 por REST, cambio de día y avisar lo que llegó sin conexión. |
| `config_window.py` necesita campo Token API | El programa de Windows usa **Código de caja** (`config_window.py:81-88`), que ya existe. No agregar el token. Falta el interruptor de sonido. |

## 1. Resumen ejecutivo

### Crítico (puede llevar a entregar mercancía sin pago, o a creer que se está escuchando cuando no)

| ID | Problema | Dónde |
|---|---|---|
| C1 | El banner verde no tiene hora ni caduca: un aviso viejo parece el pago del cliente actual. Los avisos atrasados de la cola offline también suenan y se muestran como nuevos. | `WEB/app.js:254-265` |
| C2 | Sesión vencida (12 h): la tabla deja de actualizarse en silencio y la barra sigue "En línea". | `WEB/app.js:283-287` |
| C3 | "Probar conexión" da OK con Token o Código de caja erróneos (solo consulta `/api/health`, que es público). | `CFG:504-525`, `client_config.py:182-195`, `config_window.py:169-178` |
| C4 | El servidor muestra "Servidor activo / escuchando" aunque el puerto no haya podido abrirse. | `GUI:132-141,1250`; `server/app/main.py:332-340` |

### Alto

| ID | Problema |
|---|---|
| A1 | Doble voz: el navegador y `agent_tray.py` reproducen el mismo aviso; no hay selector. |
| A2 | `socket.io` desde CDN: sin internet, la caja LAN cae a polling y sin voz en el navegador. |
| A3 | La web usa `gap` en flexbox (no existe hasta Chrome 84): en Win7/Chrome 70 los elementos quedan pegados. |
| A4 | Android: 26 vistas apiladas, sin estado de un vistazo ni alerta de rechazados. |
| A5 | Android: la notificación fija dice "escuchando pagos" aunque no haya permiso de notificaciones. |
| A6 | Android: anti-suspensión en 4 pasos sueltos, sin estado por paso ni asistente por fabricante. |
| A7 | "Rotar Token" desvincula todos los teléfonos y cajas sin confirmación. |

### Medio
Microcopy ambiguo al sincronizar; cambio de día no refresca; jerarquía débil del monto; accesibilidad básica; "Guardar" sin validación en Android; Demo Console presenta datos simulados como reales.

### Bajo
Icono de bandeja del servidor sin estado; iconos de bandeja solo por color; textos técnicos visibles ("Heartbeat", "SHA-256", "Doze").

## 2. Hallazgos por superficie

### 2.1 Web POS

**Confianza en caja**
- **C1 (Crítico)** `app.js:254-265`, `index.html:60-64`: el banner no muestra hora, canal ni antigüedad y queda indefinidamente. El servidor envía `captured_at`, `received_at` y `confirmed_channels` (`server/app/application/dtos.py:130-143`) y no se usan en el banner. El meta incluye `tts_phrase` (`app.js:261`), que repite el monto y ocupa el espacio de la hora.
- **C2 (Crítico)** `app.js:285-287`: cualquier estado distinto de 200 se ignora, incluido 401. El socket se autoriza solo al conectar, así que sigue "En línea" mientras `/api/deposits/today` falla. Solo `connect_error` maneja la sesión vencida (`app.js:152-166`). En modo polling (`app.js:116-129`) pasa lo mismo y `/api/health` sigue dando 200.
- `app.js:117`: el modo polling se declara "En línea" antes de la primera respuesta. Además no dispara banner ni voz: solo recarga la tabla. Debe decirse al cajero.
- **Medio** Sin temporizador de cambio de día: tras medianoche "Movimientos del día" (`index.html:79`) muestra ayer hasta el siguiente evento. La fecha se pinta cruda (`app.js:288`, `2026-12-26`).
- **Medio** Al reconectar no se indica cuántos avisos llegaron durante el corte.

**Audio**
- **A1** `app.js:263` reproduce siempre; `agent_tray.py:128-134` también. `btn-enable-audio` (`app.js:541-546`) llama `play()` sin fuente y `state.audioUnlocked` nunca se lee: el botón dice "Habilitado" sin comprobar nada.
- `app.js:247-251`: el bloqueo de autoplay se silencia; el cajero no se entera de que no sonó.
- `app.js:245`: si el audio falla no se usa `speakBrowserSpanishFallback`.

**Dependencias y compatibilidad (Win7 / Chrome 70+)**
- **A2** `index.html:9`: `https://cdn.socket.io/4.7.5/socket.io.min.js`. Vendorizar.
- **A3** `gap` en `styles.css:36,65,161,211,271,296` e `index.html:159,175`. Sustituir por márgenes.
- `app.js` es ES5 y usa `classList`, XHR: compatible. El comentario `app.js:1` promete IE11; no se verificó y no se recomienda como objetivo.

**Acciones peligrosas y formularios**
- **A7** `app.js:565-571`: rotar token sin `confirm()` ni mensaje de resultado.
- `app.js:685-694`: "Actualizar Ahora" reinicia el servidor sin confirmación ni aviso de que las cajas no recibirán pagos mientras tanto.
- `app.js:416-424`: desactivar usuario sin confirmación ni error visible.
- `app.js:699-701,726-728`: "Consultar"/"Exportar" sin fechas no hacen nada. `app.js:705`: un error del servidor se muestra como "Sin registros".

**Jerarquía, contraste y accesibilidad**
- Monto a 32 px (`styles.css:202-207`) y tabla a 13 px (`237`): pequeño para leer a 1–2 m. Canal mezclado con el nombre de cuenta (`app.js:303-306`) en vez de badge.
- `index.html:60`: sin `role="status"`/`aria-live`. `index.html:49-52`: pestañas sin `aria-selected`.
- Campos sin `label` (solo placeholder): `index.html:104-105,197-200,211-213`.
- `styles.css:53-59`: parpadeo infinito de 0,9 s. Suficiente con un banner rojo fijo; si se anima, respetar `prefers-reduced-motion`.
- Columna "Hash SHA-256" (`index.html:116`): ruido para el dueño; renombrar "Referencia interna".
- Estilos en línea repetidos (`index.html:144-177,200`): pasar a clases.

### 2.2 App Android

- **A4** `CFG:225-460`: todo programático; `CFG:431-456` agrega 26 vistas en una sola columna con el mismo peso. Padding en px (`CFG:229`), se ve distinto según densidad. Mezcla instalación (una vez), operación diaria y diagnóstico. "Versión v…" en el título (`CFG:233`).
- **Sin Hero** `CFG:678-706`: cuatro líneas de texto plano en mayúsculas; no incluye conexión con el servidor. `connectionResultText` arranca "sin probar" (`CFG:255`). El estado solo se refresca en `onResume` o con botón (`146-155`, `420-429`).
- **Sin alerta de rechazados** `CFG:659-676`: es una segunda línea dentro del texto de cola; no lista cuáles. Cada aviso tiene `rejectedReason`; hace falta una consulta que los liste.
- **C3** `CFG:504-525`: "OK · Conectado al servidor LAN" sin validar el token. Validar con una llamada autenticada (el heartbeat ya la hace, `PosApiClient.sendHeartbeat`) y distinguir "Servidor alcanzable" de "Teléfono vinculado".
- **A5** `SVC:137-138`: título y texto fijos "escuchando pagos / monitoreo activos". Deben reflejar permiso, enlace del lector y cola.
- **A6** `CFG:316-340`, `708-740`, `776-802`: los botones "1–4" no muestran si ya se cumplieron; el 4 se llama "Quitar Ahorro…" y solo abre una guía. No hay detección de fabricante. La guía de Nequi dice "En Android 11" aunque el teléfono tenga otra versión (`CFG:778`).
- **Mensajes (Medio)** `CFG:303-309`: Toast corto; "Cola sincronizada con el servidor" sale también con la cola vacía; "rechazó N aviso(s)" no dice qué hacer; `res.detail` expone "HTTP 401". `CFG:295-298`: "Forzar Sincronización" además reencola los rechazados sin decirlo. `CFG:647-652`: `rejectedReason` crudo como resultado de la prueba.
- **Guardar (Medio)** `CFG:482-502`: puerto inválido pasa a 8000 sin aviso, se guarda IP vacía y siempre dice "Configuración guardada". "Probar Conexión" y "Buscar y Actualizar" guardan antes de probar (`283-285`, `404-407`).
- `CFG:250`: token visible en texto plano.
- `CFG:184-198`: PIN erróneo cierra la app; el PIN bloquea incluso ver el estado.
- Recursos: `res/values/themes.xml` ya usa `Theme.Material3.Light.NoActionBar` y `build.gradle.kts` ya tiene `material:1.12.0` y `viewBinding = true`, pero `CFG` usa widgets `android.widget` y `androidx.appcompat.app.AlertDialog` (`CFG:184,206,547,728,782`). No hay `res/layout`; `strings.xml` solo tiene 3 cadenas; no hay modo oscuro.

### 2.3 Servidor de escritorio (`server_gui.py`)

- **C4** `GUI:134`: la insignia nace verde "● Servidor activo". `GUI:1250` escribe "Servidor escuchando (ip:puerto)" sin comprobar nada. Con Uvicorn 0.30.6 un puerto ocupado termina en `sys.exit(1)`; `SystemExit` no lo captura `except Exception` (`main.py:335`), así que el hilo muere en silencio (deducido del código; reproducir en Ola 2). Corrección: estado `Iniciando…` → `Escuchando` solo con `uvicorn_server.started` y hilo vivo; si no, rojo "No se pudo abrir el puerto N".
- `GUI:1337-1341`: si el refresco falla, la pantalla conserva el último estado verde (solo `logger.debug`). Mostrar "Estado sin actualizar".
- `GUI:1239`: el puerto mostrado sale de la base, no del servidor en marcha; tras cambiarlo mostrará uno que aún no escucha.
- **Bajo** `GUI:1343-1349`: icono de bandeja siempre magenta. Usar verde/ámbar/rojo y el estado en el título.
- Contraste: botón blanco sobre `#16A34A` (`GUI:604-613`) ≈ 3,3:1; usar `#15803D`.

### 2.4 Agente Windows (`config_window.py`, `agent_tray.py`)

- **C3** `config_window.py:169-178`: no prueba el código de caja. Además es síncrono y congela la ventana hasta 3,5 s. Conectar por Socket.IO (o endpoint equivalente) con el código, en un hilo.
- **A1** Sin interruptor de sonido; solo el volumen (`config_window.py:99-112`). Agregar "Anunciar pagos en este computador" (`audio_enabled`, por defecto sí) en `client_config.py` y respetarlo en `agent_tray.py:128-134`.
- `agent_tray.py:136-147`: solo dos colores; "Conectando" es igual a error (`289-294`). Agregar ámbar para "Falta o no coincide el código de caja" y un globo (`pystray` `notify`) al perder conexión >30 s. El texto "Falta el código de caja" (`143`) también sale cuando el código es erróneo.
- `agent_tray.py:121-134`: sin `audio_url` no suena ni muestra nada. Si el audio falla solo queda en el log.
- `config_window.py:32-33`: ventana fija 490x575; verificar con escala 125 % en Win7 que "Actualizar Ahora" no quede cortado.
- Opciones de repositorio y actualización (`config_window.py:90-97,134-142`) compiten con la conexión: moverlas al final bajo "Avanzado".

### 2.5 Demo Console React (`src/components/`)

- **Medio** `DeploymentGuideView.tsx:79-95`: "Probar Conexión" consulta `/api/pos/heartbeat` de la propia demo y responde "Endpoint /api/health alcanzable … Configurado hacia http://IP:puerto" sin contactar esa IP. `:264-277`: "Buscar Actualizaciones" envía `simulatedRemoteVersion` y siempre simula.
- **Medio** `PosMonitorView.tsx:68-124`: cuentas y depósitos de ejemplo sin etiqueta. `:429-439,577-600`: la prueba de sonido entra en la tabla, el total "recaudado" y el banner verde como un pago real. `:612` "Total recaudado hoy".
- `PosMonitorView.tsx:160-164,880-935`: IP, token y QR ficticios pero escaneables. `:1121-1253`: usuarios y cuentas solo en memoria, sin decirlo. `:999-1018` "Consultar GitHub API" sí pasa por `server.ts`; `:1081-1104` "Actualizar Ahora" es una animación.
- Ola 2: banda fija **"DEMOSTRACIÓN — datos simulados, no conectada a tu servidor"**; botón "Simular prueba de conexión"; excluir `MANUAL_TEST` de totales y pintarlo ámbar. No migrar ni rediseñar.

## 3. Especificación de diseño para Ola 2

Sin funciones nuevas fuera de lo listado. Orden: C1–C4 → A1–A3, A5, A7 → Web visual → Android → Demo.

### 3.1 Librería: **Bulma 0.9.4** (local)

Comprobado sobre los `.min.css` publicados:

| | Bulma 0.9.4 | Pico 1.5.10 |
|---|---|---|
| `:where(` / `:is(` (Chrome 88) | 0 / 0 | 33 / 49 |
| `@layer`, `:has(`, `gap:` flex | 0 | 0 |
| Peso | 207 KB | 74 KB |
| Tarjetas, badges, tabs, notificaciones | sí (`box`, `tag`, `tabs`, `notification`) | badges no |

**Pico queda descartado**: en Chrome 70 perdería reglas. El peso de Bulma es irrelevante en LAN. Falta la prueba visual en Chrome 70/Win7 real.

```
WEB/vendor/bulma.min.css      (0.9.4, sha256 ad3a5d3b41d7042369ade00772eead0763e9839d79568fb91ad612b2734bcfef)
WEB/vendor/socket.io.min.js   (4.7.5, sha256 73eba16bc895fdfa454e27ecb80def31ede8d861f99e175ff93b110eabec044f)
```
Rutas relativas (`vendor/...`), incluir el aviso de licencia MIT. `release.yml:96` ya empaqueta toda la carpeta `web_pos`. `socket.io` solo usa `globalThis` protegido con `typeof`. Cero CDN y cero fuentes web. Sin `gap` en CSS propio.

### 3.2 Tokens (sin variables CSS obligatorias; sirven igual en Android)

| Token | Valor | Uso |
|---|---|---|
| fondo / superficie / borde | `#F8FAFC` / `#FFFFFF` / `#E2E8F0` | base |
| texto / secundario | `#0F172A` / `#475569` | |
| marca / marca pulsada | `#C20073` / `#A30061` | solo botón primario y pestaña activa |
| ok | texto `#166534`, fondo `#ECFDF5`, borde `#16A34A` | aviso real reciente, en línea |
| alerta | `#92400E`, `#FFFBEB`, `#D97706` | PRUEBA, atrasado, atención |
| error | `#991B1B`, `#FEF2F2`, `#DC2626` | desconectado, rechazado |
| neutro | `#334155`, `#F1F5F9`, `#CBD5E1` | aviso antiguo |

Canales (siempre texto, no solo color): `Push` (azul `is-info is-light`), `SMS` (neutro), `Email` (violeta claro), `PRUEBA` (ámbar `is-warning`). El color de éxito no se usa para canales.

### 3.3 Web POS

Orden de pantalla:

```
[NequiPay POS] [● En línea]        [Sonido ▾] [Usuario] [Salir]
[ franja de problema, solo si lo hay ]
[ HERO ]
[ KPIs (admin) ]
[ Avisos de hoy: Hora | Monto | Remitente | Cuenta | Canal ]
```

**Hero** (`role="status" aria-live="polite"`), monto ≥56 px:

| Estado | Condición | Apariencia |
|---|---|---|
| Esperando | sin avisos | neutro, "Esperando avisos de Nequi" |
| Aviso nuevo | `source` real y < 2 min | verde: "AVISO DE PAGO", monto, remitente, hora, "hace 20 s", badges, cuenta |
| Anterior | ≥ 2 min | gris: "Aviso anterior · hace 14 min" |
| Atrasado | `received_at - captured_at` > 2 min | ámbar: "Llegó tarde: es de las 3:05 p. m." |
| Prueba | `MANUAL_TEST` | ámbar, borde discontinuo, "PRUEBA · No es un pago" |
| Sin conexión | socket caído o 401 | el hero se atenúa; franja roja |

La antigüedad se actualiza cada 15 s. Corregir por desfase de reloj de la caja (usar `server_time` del `heartbeat_ping`, `socketio_manager.py`). Al cargar, el hero se llena con `items[0]` (ya viene del más reciente al más antiguo) sin reproducir voz. Para un aviso atrasado, anunciar con un tono o texto distinto, o no anunciar; decisión recomendada: no anunciar en el navegador.

**Selector de sonido** (barra superior, `localStorage` con `try/catch`):
- `Sonar en esta pantalla` (por defecto en navegador normal)
- `Suena el programa de Windows` (por defecto si la URL trae `?audio=agente`, que `agent_tray.py:171-186` debe añadir)
- `Silencio` (icono y texto visibles)

Botón "Probar" al lado, local, sin difundir a otras cajas. Si `play()` falla: franja ámbar "El navegador bloqueó el sonido — tocar para activarlo". Si el MP3 falla, usar la voz del navegador. Quitar "Activar Audio Web".

**Sesión y reconciliación**: en `apiRequest`, si 401 y había usuario → mostrar login con "Tu sesión venció. Entra de nuevo para seguir viendo los avisos." Recargar el día: cada 60 s, al cambiar la fecha local, al volver a la pestaña (`visibilitychange`) y al reconectar; si hay ids nuevos tras un corte: "Llegaron 3 avisos mientras no había conexión". Errores de carga visibles, no silenciosos.

**Otros**: `confirm()` en rotar token, actualizar servidor y desactivar usuario; `label` en campos; admin en tarjetas "Vincular teléfono", "Voz", "Dispositivos", "Usuarios", "Cuentas", "Actualizaciones".

### 3.4 Android

`res/layout/activity_config.xml` + ViewBinding; tema `Theme.Material3.DayNight.NoActionBar` (con `values-night/colors.xml`); `NestedScrollView` y 16 dp de margen; `MaterialCardView`, `Chip` (no interactivo), `MaterialSwitch`, `TextInputLayout`, `MaterialAlertDialogBuilder`, `Snackbar` para resultados. Textos a `strings.xml`. La lógica de envío y cola no cambia.

1. **Hero de Estado** — un título grande y un solo botón de la acción que falta:
   - Verde "Escuchando pagos" (permiso + lector enlazado + último heartbeat autenticado correcto)
   - Ámbar "Guardando avisos sin enviar (N)" (sin servidor)
   - Rojo "No está escuchando" / "Falta vincular"
   - Chips: Notificaciones · Servidor · Batería. Línea "Último envío: hace 3 min". Refresco cada pocos segundos mientras está visible.
2. **Alerta de rechazados** (solo si `countRejected() > 0`): "El servidor rechazó N avisos", lista de monto/remitente/hora/motivo (máx. 5), "Revisa esos pagos en la app de Nequi", botón "Reintentar rechazados".
3. **Protección Anti-Suspensión 24/7** — lista con ✔/✖ y botón "Arreglar" por fila: lector de notificaciones; ajuste restringido (solo Android 13+, mientras falte el permiso); batería del agente; batería de Nequi (manual, sin ✔: Android no permite comprobarlo).
   - Switch **"Modo Caja Enchufada"**: "Mantiene la pantalla encendida mientras esta app esté abierta y el teléfono cargando." (`FLAG_KEEP_SCREEN_ON`, preferencia nueva). No prometer protección en segundo plano.
   - Botón **"Ajustes de <fabricante>"** según `Build.MANUFACTURER` (Xiaomi/Redmi/POCO, Samsung, Huawei/Honor, Oppo/Realme, Vivo, Motorola): guía de 3 pasos e intento de abrir el ajuste con `try/catch` y caída a Info de la app. Los intents de autoarranque de fabricante no son API pública y deben probarse en el equipo.
4. **Vinculación y Servidor** — "Escanear QR del Servidor" como primario; resumen "Vinculado a 192.168.0.5:8000 · Caja Principal"; campos manuales plegados en "Configurar a mano" (IP, puerto, token con ojo, alias) con errores por campo; "Guardar y probar" valida token.
5. **Canales y Mantenimiento + Diagnóstico** — switches SMS y auto-limpieza; "Limpiar notificaciones ahora"; "Enviar prueba (no es un pago)"; "Enviar pendientes"; versión y "Buscar actualización" (repositorio dentro de "Avanzado"); "Ver eventos" plegado, con copiar.

PIN: recomendado que Hero y alerta se vean sin PIN y que vinculación, canales y mantenimiento lo pidan; PIN erróneo permite reintentar. Es un cambio de comportamiento: confirmar con el dueño antes; si no, mantener el acceso actual.

Sin dirección visual extra: sin animaciones ni navegación por pestañas.

### 3.5 Escritorio Windows

Tkinter actual, sin librerías nuevas: aplicar C3, C4, interruptor de audio, color ámbar, icono del servidor con estado y "Avanzado" al final.

## 4. Microcopy recomendado

| Situación | Texto |
|---|---|
| Hero real | **AVISO DE PAGO** — $45.000 · Carlos M. · 3:05 p. m. |
| Nota fija | Es un aviso de Nequi, no el saldo. En montos altos, confirma en la app de Nequi. |
| Prueba | **PRUEBA · No es un pago** |
| Antiguo | Aviso anterior · hace 14 min |
| Atrasado | Llegó tarde: este aviso es de las 3:05 p. m. |
| Sin conexión | **Sin conexión con el servidor.** No confíes en esta pantalla: verifica el pago en Nequi. |
| Polling | Modo reducido: la lista se actualiza cada 5 s, sin voz. |
| Sesión | Tu sesión venció. Entra de nuevo para seguir viendo los avisos. |
| Sin avisos | Todavía no hay avisos hoy. |
| KPI | Avisos de hoy / Total según avisos |
| Servidor alcanzable, token mal | El servidor responde, pero el token no coincide. Escanea el QR otra vez. |
| Código de caja mal | El servidor responde, pero el código de caja no coincide. |
| Vinculado | Teléfono vinculado. Ya puede enviar avisos. |
| Cola vacía | No hay avisos pendientes. |
| Enviado | Se enviaron N avisos. |
| Sin Wi-Fi | N avisos guardados en el teléfono. Se envían solos al volver la red. |
| Rechazados | El servidor no aceptó N avisos. Revísalos en Nequi y luego pulsa "Reintentar". |
| Puerto ocupado | No se pudo abrir el puerto 8000. Cierra el otro programa que lo usa y reinicia el servidor. |
| Rotar token | ¿Cambiar el token? Todos los teléfonos y cajas dejarán de recibir avisos hasta vincularlos de nuevo. |
| Actualizar servidor | El servidor se reiniciará. Durante ese tiempo no se anunciarán pagos. ¿Continuar? |

Evitar en pantallas de cajero: "Heartbeat", "HTTP 401", "SHA-256", "Desatendida", "Doze", "LAN".

## 5. Criterios de aceptación mínimos

- Sin internet, `/pos/` carga estilos y tiempo real (ninguna petición externa).
- En Chrome 70 los espacios y el hero se ven correctos.
- Un aviso de hace 10 min no aparece en verde.
- Con la cookie vencida aparece el login en ≤ 60 s.
- Token o código erróneo nunca produce "OK".
- Con el puerto ocupado, el servidor lo muestra en rojo.
- Con el agente activo, un pago suena una sola vez.
- Android: el estado se entiende sin desplazar la pantalla en 360×640 dp.
