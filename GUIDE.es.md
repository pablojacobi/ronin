# Ronin: asistente freelance (Upwork + fuentes externas)

Ronin busca jobs en Upwork con su servidor MCP oficial y en siete fuentes
externas (Hacker News, We Work Remotely, Himalayas, Jobicy, python.org Jobs,
Working Nomads y Freelancer.com), los
filtra con una rúbrica, los puntúa con código y un LLM y redacta un borrador de
propuesta o de correo. El dueño
confirma cada envío desde la vista previa de Telegram, salvo los jobs cuyo
puntaje llega a `scoring.decisions.priority_min` (75 por defecto). En modo
live, una propuesta de Upwork se envía sola, y un aviso de una fuente externa
también, si trae correo de postulación. Telegram avisa con el
puntaje, el destino y el texto enviado. El umbral se ajusta en `rubric.yaml`.
`proposal.auto_send: false` apaga el envío solo; si la clave no está en el
YAML, queda prendido. Un aviso sin correo no se manda: Ronin no abre el enlace
de la empresa y deja la tarjeta con el texto para copiar.

No se envía sola si el modo es `dry_run`, el bot está en pausa, un límite
(propuestas del día, Connects del mes o stop-loss) no deja, no alcanza los
pisos de `scoring.decisions.auto_send_floors`, ya hay otra vista previa de
Upwork vigente, o el job está cerrado o privado. En esos casos queda
la tarjeta, o la vista previa con **Confirmar**. Si Upwork devuelve `ask_user`
(condiciones de Dispute Assistance), el envío solo acepta los términos y lo
anota en el aviso **Enviada sola**; en el flujo manual el dueño sigue viendo
**Entiendo y confirmo**. Un precio fijo sale con los milestones del borrador o,
si no los hay, por proyecto con el monto completo. Con
`proposal.prepare_priority: true` y el envío solo apagado, Ronin solo prepara
la vista previa de las prioritarias y muestra **Confirmar**. Las de 75 o más
llevan **⭐ Postulación prioritaria** cuando la tarjeta se muestra.

## Requisitos

- Python 3.12 y [uv](https://docs.astral.sh/uv/).
- Credenciales OAuth de Upwork (las crea `upwork-login`, el dueño las aprueba).
- Un bot de Telegram y el chat id del dueño.
- Claude Code CLI (`claude`) instalado, con `CLAUDE_CODE_OAUTH_TOKEN`.

## Configuración

El directorio de configuración sale de `RONIN_CONFIG_DIR` (por defecto
`~/.config/ronin`). Debe contener:

| Archivo | Contenido |
|---|---|
| `ronin.yaml` | modo (`dry_run`/`live`), modelo y esfuerzo por paso (`steps`), horarios, `proposal.ai_line` |
| `telegram.env` | `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` |
| `claude.env` | `CLAUDE_CODE_OAUTH_TOKEN` |
| `profile.md` | hechos reales del dueño (parte de `config/profile.example.md`) |
| `data.key` | clave Fernet; se crea una vez con `python -m ronin init-key` (modo `600`) |
| `smtp.env` | opcional, para postular por correo; ver más abajo (modo `600`) |
| `freelancer.env` | opcional, `FREELANCER_TOKEN` para leer y postular en Freelancer.com (modo `600`) |

En `RONIN_DATA_DIR` (por defecto `~/.local/share/ronin`) viven los archivos que
Ronin escribe:

| Archivo | Contenido |
|---|---|
| `ronin.sqlite3` | base SQLite con leads, propuestas e idempotencia |
| `upwork-oauth.json` | credenciales de Upwork (las crea `upwork-login`, modo `600`) |

`rubric.yaml` y `searches.yaml` están en `config/` del repositorio y se copian
al directorio de configuración (o se editan ahí antes de arrancar). Todas las
búsquedas, guardadas y `/buscar`, usan por defecto `verified_payment_only: true`
y `proposals_max: 30` desde el bloque `defaults` de `searches.yaml`, y cada
entrada puede sobrescribirlos.

### Búsquedas guardadas de Upwork

Cada entrada de `searches:` es una llamada a `find_jobs`; el nombre es libre y
el resto de las claves se mandan como parámetros. Además de los filtros del
esquema, una entrada acepta estas claves de control:

- `action`: `search` (por defecto) o `smart_search`. En `smart_search` solo se
  envían los filtros que admite el feed (`mode`, `days_posted`, `from_date`,
  `to_date`, tarifas, ubicación y verificación); `proposals_max` no se manda,
  pero la saturación se sigue filtrando en RONIN.
- `mode`: en `smart_search`, `best_match` (por defecto, el feed personalizado
  de Upwork ordenado por encaje) o `most_recent`.
- `days_posted`: en `smart_search`, entero mayor o igual a 1; limita a los
  avisos publicados en los últimos N días. `best_match` elige su propio
  conjunto e ignora la ventana.
- `pages`: 1 por defecto, máximo 3. Sigue `pageInfo.endCursor` hasta `pages`,
  hasta que no haya cursor o hasta una página vacía. `limit` se acota siempre a
  1–10, que es el máximo del servidor.
- `pages` y `limit` no se mandan como filtros: son control de paginación.

`load_searches` rechaza con un error que nombra la búsqueda cuando combina
`title` con `query`, combina `sort: relevance` con `title`, `skills`,
`category` o `subcategory`, combina `days_posted` con `from_date` o `to_date`,
pone más de 5 `skills`, usa una `action` desconocida, manda `query`, `title` o
`skills` en una entrada `smart_search`, o trae `mode`, `days_posted` o `pages`
inválidos. Las comprobaciones usan los `defaults` fusionados con la entrada. Las
entradas viejas siguen cargando igual.

Además del `proposals_max` que ya viaja a Upwork, RONIN lee `proposals_tier` de
cada fila y descarta antes de abrir el job los avisos cuyo tramo empieza por
encima de `proposals_max`; se cuentan como «descartadas por saturación» en el
resumen. Un tramo desconocido no se descarta.

La configuración por defecto trae seis búsquedas por `title` (Python por hora y
por proyecto, FastAPI, Rails, automation, LLM), cinco por palabra del problema
(`automate-python`, `scraping`, `api-integration`, `llm-integration`,
`django-rails-fix`), dos en español (`python-es`, `automatizacion-es`), dos de
`smart_search`: `best-match` en `best_match` y `recent-feed` en `most_recent`
con `days_posted: 3`, y tres del carril reputación (`lane-python-script`,
`lane-scraping-script` y `lane-fix-bug`). Todas usan `budget_min: 50` y
`sort: recency` salvo `python-hourly`, que usa `rate_min: 25`, las dos de
`smart_search`, que no mandan esos filtros, y las tres del carril, que usan
`budget_min: 50`, `budget_max: 300` y `proposals_max: 10`. En el peor caso son
20 llamadas a `find_jobs` por corrida. Las dos primeras buscan trabajos por
hora de menos de un mes en Rails y RAG, con al menos una contratación previa
y menos de diez propuestas. En cada lote se procesan primero los tramos que
empiezan por debajo de diez. Se conserva el orden de llegada en cada grupo.

### Puntuación y rúbrica

Las configuraciones antiguas sin tablas de tarifa, cliente o competencia
heredan los valores de `config/rubric.yaml`. Las tablas de tramos vacías o
mal formadas fallan en `ronin check` y al arrancar. El cálculo mantiene los
umbrales y pesos personalizados del dueño.

El LLM solo puntúa `autonomy` (30), `fit` (20) y los bonus. `rate` (10),
`client` (30) y `competition` (10) los calcula el código a partir de los campos
numéricos, con los cortes y pesos de `config/rubric.yaml`; así no cambian entre
corridas y el desglose mantiene los cinco criterios con motivos en español.

- `rate`: en por hora usa `hourly_max` y, si falta, `hourly_min`; en precio fijo
  usa `fixed_amount / estimated_hours`. Los cortes son >= 50 USD/h → 10,
  >= 35 → 7, >= 25 → 4 y el resto 0. Sin tarifa declarada (o fijo sin horas
  estimadas) vale `scoring.rate.neutral` (4) con el motivo «sin tarifa
  declarada».
- `client`: `hire_rate` (8, tope en 50%), contratos (4, tope en 5) y jobs con
  contratación (4, tope en 5); el feedback aporta 14 × calidad × confianza,
  donde la calidad va de 4.0 a 4.8 y la confianza es `reseñas / 5` hasta 1. Solo
  cuenta con al menos una reseña y un feedback mayor que 0; un feedback 0 o
  ausente con reseñas se trata como desconocido, no como mal cliente. El perfil
  ideal (4.9, 20 reseñas, 70% de contratación, 10 contratos y 10 jobs con
  contratación) suma 30. Un cliente sin historial vale
  `scoring.client.no_history` (6); uno con al menos 3 reseñas y feedback entre 0
  y 4.0 queda topado en `scoring.client.bad.cap` (4) con el motivo «cliente con
  feedback bajo (X.X)». Una fuente externa, que no trae `client_record`, vale
  `scoring.client.external` (12) y lo dice el motivo.
- `competition`: suma los tramos de propuestas (5), antigüedad en horas (3) y
  costo en Connects (2). Upwork usa `proposals_tier`; Freelancer usa su
  `bid_count` publicado como propuestas, y Freelancer y las demás fuentes
  externas usan la antigüedad de `published_at` cuando existe. Un dato faltante
  usa el valor neutro de cada bloque; Connects siempre falta en las fuentes que
  no son Upwork.

Los pisos de `scoring.decisions.auto_send_floors` (`client: 18`, `fit: 15`,
`autonomy: 20`) bloquean el envío o la preparación automática aunque el lead
llegue a `priority_min`: sigue siendo una tarjeta prioritaria y muestra una
línea «Piso de autoenvío no cumplido: …» con el criterio que falló. El piso de
`client` solo aplica a Upwork, que es donde existe un historial comparable; en
fuentes externas y Freelancer el cliente es un valor neutro.

### Carril reputación

El perfil del dueño todavía tiene pocas reseñas, así que Ronin tiene un segundo
camino para trabajos chicos, baratos y automatizables que suman reputación. Un
lead de Upwork que hoy quedaría en `stored` o en el resumen diario puede
mostrarse como tarjeta con la primera línea «Carril reputación: trabajo chico y
automatizable para sumar reseñas.». La decisión nueva es `reputation` y el lead
guarda `meta.lane = "reputation"`.

El bloque `reputation` de `config/rubric.yaml` es opcional: si falta, el carril
queda apagado. Configura `enabled`, `budget_min`/`budget_max` (precio fijo),
`hours_max`, `proposals_max`, `autonomy_min`, `fit_min`, `client_min_hires`,
`until_hired`, `per_week`, `connects_per_month` y `cards_per_day`. El carril
vive dentro de los filtros duros normales: `budget_min` no puede bajar de
`filters.fixed_budget_min` (50 USD) y la tarifa efectiva debe llegar a
`filters.fixed_rate_min` (25 USD/h), así que las horas estimadas quedan en
`min(hours_max, presupuesto / 25)`. Con `hours_max: 10`, un job de 50 USD
admite hasta 2 h, uno de 100 USD hasta 4 h y uno de 200 USD hasta 8 h; solo
desde 250 USD se llega a 10 h. `auto_send` viene en `false`: los leads del
carril nunca se preparan ni se envían solos salvo que lo actives; cuando lo
actives, siguen aplicando los pisos de autoenvío y el interruptor global
`proposal.auto_send`. Como `auto_send_floors.client` es 18, un cliente con 1 o
2 contrataciones casi nunca pasa el piso, así que el autoenvío del carril rara
vez se dispara.

Solo entran leads de Upwork sin descarte del puntaje, con pago verificado, al
menos `client_min_hires` contrataciones previas, horas estimadas dentro de
`hours_max`, propuestas por debajo de `proposals_max` y autonomía/encaje sobre
sus mínimos. En precio fijo se oferta el presupuesto del cliente tal cual; en
por hora, su tarifa máxima. Nunca se oferta por encima del presupuesto.

El carril se cierra solo: cuando junta `until_hired` contrataciones, cuando ya
envió `per_week` propuestas en la semana ISO, o cuando sus Connects del mes más
el costo del job no caben en `connects_per_month` ni en
`limits.monthly_connects`. Además, solo muestra hasta `cards_per_day` tarjetas
del carril por día (hora del dueño, por defecto 3); los demás leads elegibles
quedan en su decisión normal de `stored`/`digest`, sin tarjeta ni borrador. Al
cerrarse, los leads elegibles vuelven a su decisión normal y se manda un único
aviso de Telegram al alcanzar `until_hired`; subir `until_hired` después no
vuelve a armar ese aviso. `/estado` muestra si está abierto o cerrado y por
qué, además de las enviadas de la semana, los Connects del mes y las
contrataciones; si el bloque falta o el carril está apagado no agrega líneas.

### Fuentes externas

`searches.yaml` también trae un bloque `sources:` con siete fuentes externas. Si
falta el bloque de una fuente, esa fuente queda apagada y los
archivos de configuración viejos siguen funcionando.

```yaml
sources:
  hn:
    enabled: true
    threads: [hiring, freelancer]
    contract_only: true
    max_age_hours: 720
    max_new_per_run: 15
  wwr:
    enabled: true
    feeds:
      - https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss
      - https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss
      - https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss
    contract_only: true
    max_age_hours: 336
    max_new_per_run: 15
  himalayas:
    enabled: true
    queries: [python, fastapi, django, typescript, llm]
    max_age_hours: 72
    max_new_per_run: 15
  jobicy:
    enabled: true
    contract_only: true
    max_age_hours: 72
    max_new_per_run: 15
  pythonorg:
    enabled: true
    contract_only: true
    max_new_per_run: 15
  workingnomads:
    enabled: true
    categories: [development]
    contract_only: true
    max_per_company: 2
    max_age_hours: 168
    max_new_per_run: 15
  freelancer:
    enabled: true
    bids_enabled: false
    queries: [python, fastapi, django, typescript, llm]
    limit: 20
    min_fixed_usd: 500
    min_hourly_usd: 45
    max_bids: 40
    bids_per_day: 2
    bids_per_month: 6
    max_new_per_run: 15
```

- **Hacker News** lee los hilos mensuales de `whoishiring` con la API pública de
  Algolia. Por defecto usa `threads: [hiring, freelancer]`: el hilo "Who is
  hiring?" y el de "Freelancer? Seeking freelancer?". Con
  `contract_only: true`, un prefiltro determinista descarta antes de puntuar
  los comentarios del hilo de contratación que no mencionan contrato,
  contractor, freelance, part-time, hourly, "per hour" o una tarifa como
  «$50/h». En ambos hilos se descartan los freelancers que se ofrecen ("SEEKING
  WORK" al inicio o la plantilla con "Location:", "Remote:" y "Willing to
  relocate:"). Del hilo de freelancers solo quedan los comentarios que empiezan
  con "SEEKING FREELANCER". Los descartados por el prefiltro se cuentan en el
  resumen. La ventana por defecto es 720 h: con 168 h, hacia el día 8 se cae
  casi todo el hilo del mes.
- **We Work Remotely** lee sus RSS públicos. Con `contract_only: true` solo
  conserva las publicaciones de tipo contract o freelance.
- **Himalayas** consulta su API pública de búsqueda con
  `employment_type=Contractor` una vez por cada `queries` y deduplica por id.
  Usa el `applicationLink` sin cambios como enlace del lead y atribuye la
  publicación a Himalayas en la tarjeta.
- **Jobicy** consulta su API pública con `type=contract` (100 avisos) y, con
  `contract_only: true`, descarta lo que no sea contrato o freelance. El enlace
  del aviso en Jobicy queda como URL del lead y la tarjeta acredita a Jobicy.
- **Working Nomads** consulta su API pública
  (`/api/exposed_jobs/`), filtra por `categories` (sin distinguir mayúsculas) y,
  con `contract_only: true`, descarta lo que no mencione contrato, contractor,
  freelance, part-time o part time. La API no trae id: el id del lead es la URL
  sin query, sin fragmento y sin barra final. `max_per_company` (2 por defecto)
  limita cuántos avisos de una misma empresa pasan por corrida: se ordenan los
  avisos del más nuevo al más viejo y se descartan antes del tope los que superan
  `max_age_hours`, contando solo los que superaron los demás filtros, para que
  una agencia no inunde el puntuador. La tarjeta acredita a
  Working Nomads y, si no hay correo, queda **Postula aquí**.
- **python.org Jobs** lee su RSS público y, con `contract_only: true`, conserva
  solo avisos remotos o telecommute que mencionan contrato, freelance o
  part-time. El feed no publica fecha por ítem: el antigüedad se maneja por
  primera vista (deduplicación por enlace o guid) y `max_age_hours` no descarta
  avisos sin fecha. Si el aviso trae correo de postulación, sigue el flujo de
  correo como HN y WWR; si no, queda la tarjeta con el borrador y
  **Postula aquí**.
- **Freelancer.com** consulta la API oficial de proyectos activos
  (`/api/projects/0.1/projects/active/`) una vez por cada `queries`, con la
  descripción completa, `job_details` y `user_details`, y deduplica por id.
  Antes de puntuar exige USD, presupuesto fijo máximo >= `min_fixed_usd`,
  tarifa horaria máxima >= `min_hourly_usd` y `bid_count <= max_bids`. El lead
  apunta a `https://www.freelancer.com/projects/<seo_url>`.
  Los bids oficiales quedan **apagados** por defecto (`bids_enabled: false`):
  el lead llega como tarjeta con la carta, el monto, el plazo y el enlace para
  postular a mano. Con `bids_enabled: true`, en live el flujo de preview y
  confirmación usa `POST /api/projects/0.1/bids/` con `bids_per_day` (2) y
  `bids_per_month` (6) contados en la base. El token se lee de
  `FREELANCER_TOKEN` en `~/.config/ronin/freelancer.env`; nunca se imprime ni
  se registra. Sin token, la lectura pública sigue funcionando y el envío se
  rechaza con un mensaje claro. Un POST de bid nunca se reintenta.
- Himalayas y Jobicy no traen correo de postulación (`0/40` y `0/13` en la
  investigación), así que sus leads son de tarjeta: nunca se envían solos ni
  abren un navegador. Si una descripción trae un correo, aplica el flujo de
  correo como en HN y WWR; si no, la tarjeta muestra el borrador y una línea
  **Postula aquí** con el enlace.
- `max_age_hours` reemplaza a `posted_within_hours` de la rúbrica para esa
  fuente. `max_new_per_run` limita cuántos items nuevos llegan a puntuar por
  corrida: los filtros duros, los ya vistos y los que quedan en error no
  cuentan. Al llegar al tope, el resto no se guarda ni se marca como visto y
  el resumen dice cuántos quedan pendientes para la próxima.
- Los filtros de tarifa y presupuesto solo actúan si la publicación los declara;
  Connects no aplica a fuentes externas. Freelancer aporta sus propuestas con
  `bid_count` y todas las fuentes usan la fecha publicada cuando existe.
- Un job de precio fijo se descarta si su tarifa efectiva estimada
  (`presupuesto / estimated_hours`) queda bajo `filters.fixed_rate_min` de
  `rubric.yaml` (25 USD/h por defecto). Si el puntaje no estima horas, la regla
  no descarta; un job por hora no la usa. El motivo queda en español, por
  ejemplo «tarifa estimada USD 12.5/h < 25/h».
- Una fuente que falla se registra, suma un error al resumen y no detiene a las
  demás.

### Invitaciones de Upwork

Una invitación de cliente es la fuente de mayor conversión y no cuesta
Connects. En cada corrida programada Ronin sincroniza las invitaciones antes
de las búsquedas: pagina sus invitaciones pendientes
(`list_freelancer_proposals action=invitations`, de a 10 y siguiendo el cursor
hasta 5 páginas) y como máximo ingiere `invitations_max_new_per_tick` (5 por
defecto) por corrida; el resto espera a la siguiente. Si el job todavía no es
un lead, lo lee con `find_jobs get` y lo ingiere como un lead normal de origen
`upwork` con `meta["invited"] = True` y, cuando existe, el uid de la
invitación en `meta["invitation_uid"]`.

Si el job ya existe como lead, la invitación lo actualiza en vez de duplicarlo:
los leads nuevos, puntuados, con tarjeta, digest, en error o descartados por
filtros o puntaje se marcan como invitados, se les quita el descarte, se
vuelven a puntuar si no tienen puntaje y reciben la tarjeta de invitación una
sola vez. Un lead en vista previa marca la invitación, caduca la vista previa y
recibe la tarjeta. Un lead en envío o ya enviado solo queda marcado como
invitado, sin tarjeta.

Las invitaciones se saltan los filtros duros salvo «no se puede postular» y
siempre llegan como tarjeta con la primera línea «📩 Invitación de cliente» y
el enlace del job, sin importar el puntaje. Nunca se envían ni se preparan
solas: responder una invitación es una acción distinta de Upwork y la hace el
dueño desde el enlace. La tarjeta no ofrece «Preparar envío»; si se intenta
preparar o confirmar una invitación, Ronin responde «Responde la invitación en
Upwork» con el enlace y deja el lead con tarjeta.

### Tarjetas largas y reenvíos

Telegram limita cada mensaje a 4096 unidades UTF-16 (un emoji cuenta 2). Si una
tarjeta con su carta supera el límite, se envía en varios mensajes en orden,
con los botones solo en el último; se registra el `message_id` de ese último
mensaje. Si la
entrega falla (por ejemplo, por un error de Telegram), la corrida sigue con los
demás leads, se avisa con el id del lead y el lead queda en `carded` sin fila en
`lead_messages`. En la siguiente corrida programada, antes de buscar, Ronin
reenvía las tarjetas `carded` sin fila en `lead_messages` de las últimas 72
horas, de la más vieja a la más nueva, con una espera mínima de 30 minutos desde
la última actualización del lead para no duplicar una tarjeta que se está
entregando en ese momento. El reenvío corre bajo el mismo candado que la
búsqueda, así que dos corridas superpuestas nunca envían la misma tarjeta dos
veces. Si falla la entrega de una invitación ya conocida, su tarjeta queda
marcada como pendiente y también se reintenta en el siguiente reenvío. Las
tarjetas anteriores a la tabla `lead_messages` (agregada el 2026-12-15) no se
reenvían porque pudieron haberse entregado sin registro.

### Respuestas de clientes en Upwork

Cuando una propuesta ya se envió, Ronin revisa su sala con
`list_freelancer_proposals action=get_room` (solo lectura; nunca responde ni
escribe en Upwork). Revisa como máximo `client_replies.max_rooms_per_tick`
salas por corrida, solo propuestas de los últimos 30 días con `proposal_id`
conocido (se guarda en `lead.meta` al leer las propuestas en `maintenance`), y
respeta `client_replies.poll_minutes` entre revisiones. Las salas se ordenan
por la última revisión, de la más antigua a la más reciente, para que todas
roten aunque haya más leads que el tope. La revisión también corre en el
esquema antiguo de horas fijas (`schedule`), siempre con el mismo intervalo.

La identidad propia se arma solo con identidades vistas en la sala: el
remitente de cualquier mensaje cuyo texto empiece por los primeros 200
caracteres de la carta enviada (espacios normalizados), y el `org_uid` solo si
algún mensaje lo trae como remitente (los ids de la sala pueden ser de usuario,
no del org). Un mensaje solo cuenta como respuesta del cliente si tiene
remitente no vacío y ese remitente no es propio. Si la sala no permite
establecer ninguna identidad propia, no se avisa nada y el log guarda solo las
claves, una vez por lead. También se ignoran los mensajes sin
fecha, sin texto, los de tipo sistema, evento, oferta, invitación o propuesta
enviada, y los idénticos a la carta. La forma exacta de la sala no está
verificada: ante cualquier duda se falla cerrado y no se manda tarjeta.

Cada lead guarda un máximo de fecha y los ids de los últimos 50 mensajes
vistos. Un mensaje genera tarjeta solo si su id es nuevo, su fecha supera ese
máximo y la fecha de envío de la propuesta; los mensajes se ordenan por fecha,
nunca por posición en la lista. El estado se guarda justo después de mandar la
tarjeta, así que un corte puede repetir un aviso pero no perder una respuesta.

Ante una respuesta nueva, Ronin manda una sola tarjeta por lead y por corrida
con el título del job y el mensaje del cliente, un botón «Abrir en Upwork»
cuando hay enlace conocido, y aparte el borrador en monoespaciado, generado con
el paso `draft` y el prompt `draft_reply.md` (en el idioma del cliente, corto,
con un siguiente paso y sin inventar datos fuera de `profile.md`). El mensaje
del cliente y el borrador van solo al chat del dueño, nunca a los logs. La
respuesta deja el lead en `replied` con origen `auto`, así que cuenta en el
reporte semanal; el dueño decide si copia el borrador y lo envía a mano.

### Correo

Para postular por correo desde la dirección del dueño, crea `smtp.env` en el
directorio de configuración con una contraseña de aplicación de Google:

```sh
umask 077
cat > ~/.config/ronin/smtp.env <<'EOF'
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=tu-correo@gmail.com
SMTP_PASSWORD=la-contraseña-de-aplicación
SMTP_FROM=tu-correo@gmail.com
EOF
chmod 600 ~/.config/ronin/smtp.env
```

El bloque `email` de `ronin.yaml` es opcional: `allowed_links` es la lista de
URLs propias que el borrador puede citar, `follow_up_days` son los días que
espera Ronin antes de ofrecer un seguimiento (4 por defecto) y
`follow_up_window_days` es la ventana extra para ofrecerlo (3 por defecto), de
modo que la primera corrida tras desplegar no llene de tarjetas los leads
viejos. Copia los valores de ejemplo de `config/ronin.example.yaml` y reemplaza
los marcadores por tus URLs reales.

Ronin nunca imprime ni registra esas variables. Si `smtp.env` falta, los leads
con correo igual reciben borrador y al confirmar Ronin devuelve el texto para
copiarlo junto con la dirección de destino. Los logs de correo guardan solo el
dominio del destinatario, nunca la dirección completa, el asunto ni el cuerpo.

### Freelancer.com

Para habilitar los bids por API crea el token en
`https://accounts.freelancer.com/settings/develop` (Personal Access Token) y
guárdalo en su propio archivo:

```sh
umask 077
cat > ~/.config/ronin/freelancer.env <<'EOF'
FREELANCER_TOKEN=tu-token-personal
EOF
chmod 600 ~/.config/ronin/freelancer.env
```

El token solo se usa como cabecera `freelancer-oauth-v1`; Ronin nunca lo
imprime ni lo escribe en logs. El id de postulante se obtiene una vez de
`GET /api/users/0.1/self` y queda cacheado en la base. La lectura de proyectos
funciona sin token; sin token el envío de bids se rechaza con un mensaje claro.

Ejemplo de `ronin.yaml`:

```yaml
mode: dry_run            # dry_run por defecto
model: claude-opus-5-5
fallback_model: claude-sonnet-5-5
timezone: America/Santiago
# Búsquedas cada N minutos (mínimo 15). Incluye la sincronización de
# invitaciones, que corre antes de cada búsqueda. Si se omite, usa 45.
# Para volver a la lista `schedule`, decláralo explícitamente en null.
search_interval_minutes: 45
active_hours: ["07:00", "23:30"]
# Alternativa sin intervalo: horas fijas de búsqueda (e invitaciones antes).
# schedule: ["09:00", "14:00", "19:00"]
# Máximo de invitaciones nuevas a ingerir por corrida.
invitations_max_new_per_tick: 5
# Avisos cuando un cliente responde en Upwork.
client_replies:
  enabled: true
  poll_minutes: 30
  max_rooms_per_tick: 10
llm_timeout_seconds: 120
research_timeout_seconds: 240
steps:
  score:
    model: claude-sonnet-5-5
    effort: medium
  draft:
    model: claude-opus-5-5
    effort: high
  answer:
    model: claude-opus-5-5
    effort: high
  research:
    model: claude-sonnet-5-5
    effort: medium
proposal:
  auto_send: true           # false: las de priority_min esperan confirmación
  prepare_priority: false   # true para preparar las prioritarias si auto_send es false
  ai_line: >-
    P.S. I use AI tools in my workflow, including to draft this note.
    I review everything myself, and it's part of how I deliver fast.
```

`search_interval_minutes` programa una corrida cada N minutos (mínimo 15;
por defecto 45) que sincroniza primero las invitaciones de Upwork y después
hace las búsquedas, solo entre `active_hours` (por defecto
`["07:00", "23:30"]`, en la zona del dueño). Si se omite, se usa 45; si se
declara explícitamente como `null`, se usa la lista `schedule` de horas fijas,
que también sincroniza invitaciones antes de cada búsqueda.
`invitations_max_new_per_tick` limita cuántas invitaciones nuevas se ingieren
por corrida (5 por defecto); el resto queda para la siguiente.

`client_replies` controla los avisos de respuestas de clientes en Upwork.
`enabled` (true por defecto) los apaga por completo; `poll_minutes` (30 por
defecto) es el intervalo mínimo entre revisiones de salas y
`max_rooms_per_tick` (10 por defecto) el tope de salas revisadas por corrida.

`steps` es opcional: cada paso (`score`, `draft`, `answer`, `research`) toma su
`model` y su `effort` (`low`, `medium`, `high`, `xhigh` o `max`; un valor
inválido detiene el arranque). Por defecto, `score` y `research` usan
`claude-sonnet-5-5` con esfuerzo `medium`, y `draft` (incluido el correo) y
`answer` usan `claude-opus-5-5` con esfuerzo `high`. Un `model:` en la raíz
sigue aplicando como modelo de los pasos que no declaren uno propio, y
`fallback_model` es el respaldo de cada paso (salvo `research`, que no
reintenta). `ronin check` imprime el modelo y el esfuerzo de cada paso.

`llm_fallback` es opcional: si Claude falla incluso con su `fallback_model`,
Ronin intenta en orden proveedores compatibles con OpenAI para los pasos
`score`, `draft`, `draft_email` y `answer`. Cada entrada lleva `name`,
`base_url`, `model`, `api_key_env` (el nombre de la variable que guarda la
clave, nunca la clave en el YAML), `sources` y opcionalmente
`timeout_seconds`. La clave se busca primero en esa variable de entorno y, si
no está, en `<config_dir>/llm.env` (archivo opcional con formato `KEY=value`,
modo `600`, igual que `claude.env`):

```yaml
llm_fallback:
  - name: hive
    base_url: https://api-cdn.thehive.ai/api/v3
    model: deepseek-ai/deepseek-v4.1-flash
    api_key_env: HIVE_API_KEY
    sources: [upwork, hn, wwr]  # de pago, con opt-out de entrenamiento
  - name: opencode-free
    base_url: https://opencode.ai/zen/v1
    model: deepseek-v4.1-flash-free
    api_key_env: OPENCODE_API_KEY
    sources: [hn, wwr]  # el tier gratis nunca recibe datos de Upwork
```

Un proveedor solo se usa si la fuente del lead está en sus `sources`; sin fuente
conocida no hay respaldo. Si la clave falta tanto en el entorno como en
`llm.env`, el proveedor se omite con un aviso en el log (la variable de entorno
tiene prioridad sobre el archivo). `research` nunca usa respaldo. Si todos
fallan al puntuar, el lead queda en `new` para reintentar en la próxima búsqueda
y se avisa una sola vez por racha. Si un proveedor de respaldo redactó el
borrador, la tarjeta lo marca como «Borrador de respaldo». La entrada
`opencode-free` no es usable por ahora porque su gateway rechaza llamadas de
API con `FreeUsageLimitError` (los modelos gratis solo funcionan dentro de la
app de OpenCode); queda en el ejemplo como proveedor restringido a `hn`/`wwr`.

`mode: live` solo debe activarse en el servidor del dueño. En `dry_run` nunca se
llama `confirm_preview`.

## Uso

```sh
python -m ronin init-key    # una vez en el host: crea data.key con modo 600
uv run ronin upwork-login   # una vez, con navegador y aprobación manual
uv run ronin run            # bot de Telegram + búsquedas programadas
uv run ronin status         # modo, envíos de hoy, Connects del mes
uv run ronin check          # preflight: archivos, permisos, binario y modo
uv run ronin maintenance    # purga texto crudo > 24 h, borradores rechazados > 30 días y revisa stop-loss y resultados
uv run ronin notas          # imprime las notas dejadas con /nota
uv run ronin borradores     # imprime borradores rechazados descifrados (--lead N, --limit N)
uv run ronin reporte        # resultados y tasas por fuente, búsqueda, puntaje y precio (--days N)
uv run ronin demo           # modo demo: datos sintéticos, sin Upwork ni LLM reales
```

`init-key` no sobrescribe una clave existente. Si falta `data.key`, la app se
detiene con una sola línea que recuerda correrla.

### Si la sesión de Upwork vence

Los tokens se renuevan solos antes de cada uso. Si el aviso dice que la
sesión venció y no se pudo renovar, hay que volver a entrar a mano. El aviso
sale una sola vez por racha; un uso que sí funciona lo vuelve a armar.

```sh
uv run ronin upwork-login
```

Eso abre el navegador y pide aprobación manual. Mientras tanto Ronin no busca
ni envía nada en Upwork. Un corte de red al renovar no manda ese aviso.

En Telegram: `/buscar [texto]`, `/hn`, `/wwr`, `/himalayas`, `/jobicy`,
`/pythonorg`, `/workingnomads`, `/freelancer`, `/estado`, `/pausa`, `/reanudar`,
`/resultado <lead_id> <resultado>` y `/reporte [días]`. Cada comando de
fuente corre esa fuente al
momento y termina con el resumen, igual que `/buscar`. Un `/buscar` manual
espera las ventanas de límite de Upwork (muestra «Buscando…» hasta terminar) y
solo corre una búsqueda a la vez: otro comando de búsqueda responde que ya hay
una en curso. La corrida programada
cubre Upwork, las invitaciones y todas las fuentes habilitadas, con una línea
de resumen por fuente; el resumen solo se manda cuando hay algo que contar.
`/estado` indica si el correo está configurado o no y los envíos de hoy
por fuente.

También se puede mandar un enlace de job de Upwork (se lee con `find_jobs get`)
o pegar el texto de un job de otro portal (se puntúa y redacta igual; el envío
final lo pega el dueño a mano).

Al pulsar un botón lento (**Preparar envío**, la forma de pago o **Enviar**),
el botón cambia a «⏳ …» y queda desactivado hasta que termina, así el toque se
nota de inmediato y no se puede repetir por accidente.

### Jobs de precio fijo: forma de pago

Para un job de precio fijo, la tarjeta propone un primer tramo chico que prueba
el trabajo y luego el resto. Al pulsar **Preparar envío**, Ronin pregunta
**Por milestones** (muestra el reparto propuesto) o **Por proyecto**, y recién
entonces llama a Upwork con `payment_mode` y, si corresponde, `milestones`.
Cada tramo lleva descripción, monto positivo y fecha opcional `YYYY-MM-DD`; los
montos deben sumar exactamente el monto cobrado. Si Upwork responde
`terms_required` u otro `next_step` sin vista previa, Ronin muestra ese texto en
un solo mensaje y deja el lead en `carded`.

La vista previa muestra la forma de pago y los tramos. Si Upwork incluye un
texto `ask_user` (por ejemplo, las condiciones de Dispute Assistance), en el
flujo manual Ronin lo muestra tal cual y el botón de confirmación dice
**Entiendo y confirmo**. El envío automático acepta esas condiciones solo,
registra el lead en el log y agrega «Términos de Upwork aceptados (Dispute
Assistance).» al aviso de enviada. Un job fijo sin milestones se prepara solo
como `by_project` con el monto completo. Nunca se muestran ni se aceptan
sugerencias de boost.

Cualquier cambio posterior a la vista previa —monto, carta, respuestas de
screening o milestones, ya sea por **Editar** o por una propuesta de la
conversación— invalida el `preview_id` de Upwork y devuelve el lead a `carded`
con un botón **Preparar envío**. El botón **Confirmar** de la vista previa
anterior se niega con un aviso claro y hay que preparar una vista nueva para
enviar los valores nuevos. Después de un envío exitoso Ronin quita el teclado de
la vista previa, así que **Confirmar**/**Editar**/**Cancelar** dejan de estar
activos. Telegram procesa las actualizaciones de una en una, así que un doble
toque o un callback duplicado del cliente llega como una segunda actualización
después de que el envío ya terminó; la versión anterior volvía a poner el
teclado original al salir y reactivaba **Confirmar**. Ahora el estado del lead
decide: el segundo callback no reenvía nada y solo responde una vez con «Ya se
envió.» como aviso emergente, sin agregar un mensaje al chat.

Si Upwork dice que un job está cerrado o privado (una vista previa con
`can_apply: false` o el error `PERMISSION` de «can't be opened»), Ronin descarta
el lead con motivo «cerrado o privado por el cliente» y no reintenta. En el
flujo manual avisa en una línea; en el automático solo lo deja en el log y no
manda tarjeta.

Ante errores transitorios de Upwork (mensajes «Try again», 5xx o cortes de
red), Ronin reintenta hasta tres veces con espera de 2, 4 y 8 segundos en las
lecturas y en la creación de la vista previa. «Could not read this job's
payment terms. Try again.» es transitorio. Nunca reintenta `confirm_preview`
ni un error `PERMISSION`. Si la creación de la vista previa sigue fallando
tras los reintentos, Ronin consulta `find_jobs get` una vez: si ahí aparece el
error de job cerrado o privado, descarta el lead; si no, avisa qué falló y que
no se envió nada, con un botón **Reintentar** en el flujo manual.

### Hablar con una tarjeta

El dueño puede responder (reply de Telegram) a cualquier mensaje de Ronin sobre
un lead con texto libre: «¿podemos armar un scraper?», «hazla más vendida»,
«¿por qué 68?», «baja a 150», «milestones 50/150». Ronin guarda el id de cada
mensaje enviado y lo asocia al lead, así que el reply encuentra el job.

La respuesta la redacta el mismo CLI sin herramientas, en español y corta, con
el texto del job (si todavía existe; si ya se purgó, lo dice), el desglose del
puntaje, la carta, el monto, los términos, el perfil, la rúbrica y el hilo. Si
el dueño pide un cambio, la respuesta puede traer una propuesta de carta, monto
o milestones; Ronin muestra **Usar esta versión** / **Descartar** y nada cambia
sin el toque. Al aplicar se repiten las validaciones de **Editar** (línea de IA
al final, sin contactos externos, largo máximo) y la validación de milestones;
un lead en `preview_ready` vuelve a `carded` y su vista previa de Upwork queda
invalidada. El hilo se guarda cifrado por lead
y se purga junto con el texto del job a las 24 h.

Un mensaje que no es reply también puede ser conversación: si trae un enlace
de Upwork se lee el job; si parece una publicación pegada (más de 400
caracteres, o al menos 4 líneas con más de 200 caracteres) se puntúa como texto
pegado; si es un mensaje corto, Ronin lo manda a `converse` sobre el último lead
que mostró (el último
mensaje registrado). Si todavía no mostró ninguno, pide responder al mensaje
del trabajo del que se quiere hablar. La conversación y los cambios funcionan
para leads de cualquier puntaje y en cualquier estado visible (`carded`,
`digest`, `stored`, `preview_ready`). El flujo pendiente de **Editar** sigue
teniendo prioridad.

### Investigación web

El paso de respuesta no tiene internet. Si la pregunta necesita datos actuales,
la respuesta puede traer hasta dos `research_queries`, que aparecen como
botones **Buscar: <consulta>**. Solo al pulsar, una llamada aparte usa el CLI
con las herramientas de búsqueda y lectura web habilitadas y ninguna otra (sin
archivos ni shell), con un prompt que contiene únicamente la consulta, nunca el
texto del job, el perfil, la carta, el hilo ni ids. Ronin se niega a consultar
dominios de `upwork.com`. Los hallazgos (cortos, con URLs de fuente y tope de
largo) se agregan al hilo y la respuesta se vuelve a redactar. Las fallas y los
timeouts se muestran como una sola línea.

La investigación usa su propio plazo, `research_timeout_seconds` (240 s por
defecto), y no reintenta con el modelo de respaldo: una sola llamada. Si falla
por timeout, error o porque no devolvió hallazgos, Ronin agrega al hilo que esa
consulta no se pudo completar, avisa «No pude completar la búsqueda; te respondo
con lo que tengo.» y aun así redacta la respuesta. Esa respuesta usa solo lo que
ya está en el hilo, dice qué no pudo verificar y no vuelve a proponer la misma
consulta.

### Notas para el desarrollador

`/nota <texto>` guarda una nota de mejora del dueño (en la base de datos, sin
cifrar y sin registrarse en los logs) y responde «Anotado.». `ronin notas` las
imprime.

### Borradores rechazados

Cuando un borrador falla por contacto externo (correo, teléfono, enlace,
dominio o handle), por validación de la rúbrica o por un error inesperado con
salida del modelo, Ronin guarda el borrador completo cifrado con Fernet en la
tabla `rejected_drafts`, junto con lead, número de intento, motivo, tipo y
fragmento que coincidió. El aviso al dueño y `last_error` incluyen el fragmento
corto, por ejemplo `teléfono: "+56 9 1234 5678"`. Guardar es best-effort: si
falla, se registra en el log y el flujo del lead sigue igual. `ronin borradores
[--lead N] [--limit N]` los imprime descifrados, del más nuevo al más viejo,
solo en la consola del host; nunca los envía a ninguna parte. `maintenance`
purga los de más de 30 días. Volver a compartir por Telegram el enlace de un
lead en `error` lo puntúa y redacta de nuevo (si ya no falla, pasa a `carded` o
`digest`).

### Resultados y reporte

Cada lead enviado guarda un resultado (`outcome`) con fecha y origen:
`none`, `viewed`, `replied`, `interview`, `offer`, `hired`, `declined` o
`no_response`. Solo un lead en `sent` puede tener un resultado distinto de
`none`, y un resultado nunca retrocede (por ejemplo, `interview` no vuelve a
`viewed`).

- En Upwork, `maintenance` lee las propuestas del dueño con `list_proposals`
  (10 por página, hasta 5 páginas por estado, de la más recientemente
  modificada a la más vieja), desenvuelve
  `data.vendorProposals.edges[].node` y usa `status.status`, sin distinguir
  mayúsculas. `Accepted`, `Activated` y `Pending` no fijan resultado por sí
  solos; `viewedByClient` los marca como `viewed`. `Offered` es `offer`,
  `Hired` es `hired`, `Declined` y `Withdrawn` son `declined`, y `Archived`
  es `no_response` solo si el lead aún no tiene resultado. El enlace al job
  sale de `marketplaceJobPosting.id`; un estado desconocido se ignora y solo
  se registra su nombre en el log. El stop-loss sigue igual.
- En Telegram, `/resultado <lead_id> <resultado>` lo fija a mano (útil para
  correo y Freelancer). Responder a una tarjeta con `/resultado <resultado>`
  también funciona. Se aceptan alias en español: `visto`, `respondió`,
  `entrevista`, `oferta`, `contratado`, `rechazado`, `sin_respuesta`. El origen
  queda como `owner`.
- Un lead enviado con `none` pasa a `no_response` a los 14 días en
  `maintenance` (origen `auto`).
- `uv run ronin reporte [--days N]` y `/reporte [días]` muestran, para la
  ventana (28 días por defecto), cuántos se enviaron y las tasas de respuesta,
  entrevista y contratación por fuente, búsqueda guardada, banda de puntaje
  (50-59, 60-74, 75+) y tipo con banda de precio. El nombre de la búsqueda se
  guarda en `lead.meta` al ingerir. Los lunes a las 09:00 (hora del dueño) el
  bot manda el reporte solo. Para Upwork también se agrupan las vistas,
  entrevistas, contratos y Connects por competencia y horas estimadas.
  Las vistas se dividen por la cantidad de datos conocidos. Un guion indica
  que falta el dato. Los grupos históricos desconocidos se indican con `?`.

### Flujo de correo

- Ronin extrae el correo de postulación del texto de la publicación, incluidas
  formas ofuscadas como `nombre [at] dominio [dot] com`, `nombre (at)
  dominio.com` o `nombre at dominio dot com`. No usa el LLM para esto.
- Si hay correo, el borrador es un asunto y un cuerpo en inglés (español si la
  publicación está en español), de máximo 1500 caracteres, con solo hechos del
  perfil, firmado con el nombre del perfil. El programa agrega la línea de IA de
  `proposal.ai_line`.
- El cuerpo abre con el gancho en las dos primeras líneas: un detalle concreto
  del anuncio y cómo lo abordarías desde el primer paso, sin saludos ni
  presentaciones genéricas. Usa una prueba concreta del perfil (nunca inventa
  experiencia, métricas, clientes ni logros), evita listas de tecnologías y
  elogios vacíos, y cierra con una sola llamada a la acción fácil de responder.
  Solo promete plazos, métricas o alcance si la información los sustenta.
- El asunto es específico del job, en inglés y de menos de 70 caracteres (no
  "Hello" ni el título tal cual).
- Enlaces: el cuerpo y el asunto solo pueden incluir hasta dos URLs de
  `email.allowed_links` (lista de URLs propias en `ronin.yaml`). La comparación
  ignora mayúsculas, `http`/`https`, `www.` y puntuación final, y una entrada
  permite su host y cualquier ruta bajo esa ruta. Ronin quita los enlaces con
  esquema, los dominios sin esquema (`dominio.com/ruta`), los enlaces markdown y
  los `mailto:` que no sean la dirección de envío del dueño; un correo o
  teléfono que no sea un enlace permitido sigue rechazando el borrador. Si quitó
  algo, la tarjeta avisa «Se quitó un enlace no permitido; revisa el texto antes
  de enviar».
- Si no hay correo, el lead es manual: la tarjeta muestra la URL de la
  publicación y el paso final devuelve el texto para copiar. Ronin nunca abre el
  enlace de postulación de la empresa.
- **Preparar envío** muestra Para, Asunto, el cuerpo completo y "DRY RUN"
  cuando no está en vivo. **Confirmar** en `dry_run` responde "DRY RUN: no
  enviado" y no abre conexión SMTP.
- En `live`, Ronin aplica los límites, reclama el envío con una clave
  `sha(source:job_id:destinatario)` y manda un correo de texto plano con
  STARTTLS, `Message-ID`, sin adjuntos ni copias. No hay reintentos.
- Accepted pasa a `sent`; una falla de autenticación o un destinatario rechazado
  antes de DATA pasa a `failed`; cualquier error durante o después de DATA, o un
  timeout, pasa a `send_unknown`.
- Se rechaza un envío si ya hay otro lead con el mismo destinatario en
  `sending`, `sent` o `send_unknown` en los últimos 30 días.
- **Seguimiento**: el mantenimiento diario busca leads de correo enviados entre
  `email.follow_up_days` y `follow_up_days + email.follow_up_window_days` días
  atrás (4 y 3 por defecto) sin respuesta. Si el resultado aún no alcanza
  `replied`, prepara UN solo seguimiento de 2 a 4 frases que referencia el primer
  correo y aporta un punto nuevo (sin culpabilizar ni repetir el mensaje), y lo
  manda como tarjeta con **Confirmar** y **Cancelar**. Nunca se envía solo, la
  tarjeta funciona igual en `dry_run`, y no se prepara un segundo seguimiento
  para el mismo lead aunque se cancele o falle el borrador dos veces. El envío
  se reclama de forma atómica: un envío en curso, ya enviado o con resultado
  desconocido no se repite; una falla definitiva libera el intento para que el
  dueño pueda reintentar. El texto queda en `lead.meta["follow_up"]` con la hora
  en que se ofreció y, si se envió, la hora del envío.
- `proposals_per_day` y el stop-loss cuentan todas las fuentes juntas;
  `monthly_connects` sigue siendo solo de Upwork.

### Modo demo

Para grabar el flujo real sin tocar Upwork, Freelancer, SMTP ni ningún LLM, usa
`ronin demo`. Construye el mismo `RoninService` y el mismo bot de Telegram, pero
inyecta un cliente de Upwork falso (1 o 2 jobs inventados en inglés, con
cliente, presupuesto y competencia verosímiles), un LLM falso con una
puntuación y una carta ya escritas, y un SMTP que nunca envía. Al arrancar
comprueba que esos tres objetos son los falsos y se niega a seguir si no lo
son. Las tarjetas dicen "enviado" porque todos los clientes de salida son
falsos: no hay ninguna ruta a una red real y el scheduler queda apagado.
La interfaz del demo va en inglés (`ui_language: en`), igual que los jobs y las
cartas; el bot normal sigue en español (`ui_language: es` por defecto).

Pasos exactos:

1. Crea un bot de prueba con BotFather y guarda su token en
   `~/.config/ronin-demo/telegram_token` (solo el token, sin comillas).
2. Arranca el demo una vez con `uv run ronin demo` y detenlo: la primera
   corrida crea `~/.config/ronin-demo/ronin.yaml` desde
   `config/demo/ronin.demo.yaml`. No copies ese archivo a mano.
3. Pon tu chat id numérico en `telegram_chat_id` dentro de ese `ronin.yaml` y
   vuelve a arrancar el demo:

   ```sh
   uv run ronin demo
   ```

   La primera corrida completa `ronin.yaml`, `rubric.yaml`, `profile.md` y
   `searches.yaml` en ese directorio si faltan, crea una base SQLite nueva en
   `~/.local/share/ronin-demo` y deja la marca `.ronin-demo` en los directorios
   de configuración y de datos. Solo escribe la marca en un directorio sin
   `ronin.yaml` (configuración) o sin base (datos), y solo borra una base
   existente si esa marca ya está presente; si hay un `ronin.yaml` o una base
   (`ronin.sqlite3` o sus `-wal`/`-shm`) sin marca, se niega a seguir sin tocar
   nada.
   Si vienes de una configuración de demo hecha a mano y el directorio ya tiene
   `ronin.yaml` sin la marca `.ronin-demo`, el arranque se niega y dice cómo
   seguir: si es tu directorio de demo, crea la marca con
   `touch <dir>/.ronin-demo` (por ejemplo
   `touch ~/.config/ronin-demo/.ronin-demo`); si no, usa `--config-dir` con otro
   directorio. Para una base sin marca, el aviso equivalente pide `--data-dir`.
4. En Telegram, mándale `/demo` al bot de prueba: reinicia los leads del demo,
   ingiere los jobs sintéticos y publica las tarjetas con su desglose. Puedes
   mandar `/demo` de nuevo para repetir la grabación con tarjetas nuevas. Desde
   ahí sigue la tarjeta: **Preparar envío** → preview → **Editar** (manda otra
   carta; la vista previa anterior se invalida y hay que **Preparar envío** de
   nuevo) → **Confirmar** → "Proposal sent to Upwork.".

`--config-dir DIR` y `--data-dir DIR` cambian ambas rutas. El comando se niega a
arrancar si alguna resuelve a los directorios de producción
(`~/.config/ronin` o `~/.local/share/ronin`) o a los valores de
`RONIN_CONFIG_DIR`/`RONIN_DATA_DIR`. El demo también inyecta un cliente HTTP
que falla en cualquier petición y deja `sources` vacío, así que ningún comando
del bot (`/buscar`, `/hn`, `/wwr`, etc.) consulta la red. No usa la `data.key`, `smtp.env`,
`freelancer.env` ni la sesión OAuth de producción; crea su propia `data.key` en
el directorio de demo. El modo demo no envía correo
ni consulta fuentes externas; el perfil de `config/demo/profile.md` es inventado
y solo sirve para las cartas de ejemplo.

## Garantías de seguridad

- Lista blanca de pares herramienta+acción del MCP; lo demás lanza error.
- `confirm_preview` solo con `type=proposal`: desde el botón de aprobación, o
  desde el envío automático (live, puntaje >= `priority_min`; si Upwork pide
  `ask_user`, se aceptan los términos de Dispute Assistance y se avisa).
- Boost siempre 0 y sin adjuntos de archivos. Nunca se aceptan ofertas.
- Una tarjeta manual de Upwork admite un proyecto del portafolio elegido
  por el dueño antes de preparar la propuesta. El archivo opcional
  `portfolio.yaml` del directorio privado de configuración contiene hasta
  ocho pares como `'123456789': 'API con pruebas'`. Solo se usan IDs de
  proyectos propios. El modelo no puede seleccionarlos. Las propuestas
  automáticas no incluyen destacados.
- Las cartas iniciales de Upwork apuntan a 65–100 palabras antes de la nota
  de IA. Si superan 110 palabras se pide una segunda redacción.
- Un job, una propuesta: clave única en SQLite, chequeos de invitaciones y
  propuestas existentes (el chequeo previo al envío lee hasta 4 páginas de 25
  propuestas por estado, de la más nueva a la más vieja), y máquina de estados
  `new → scored → carded → preview_ready → sending → sent | send_unknown | failed`.
  Si el fallo ocurre antes de reclamar el envío (token rechazado, usuario de
  Freelancer inaccesible, límite local), `preview_ready → failed`, y desde
  `failed` el lead puede volver a `carded` para reintentar.
- Antes de `sending` se guarda una clave de idempotencia. Si Ronin se reinicia en
  `sending`, el lead pasa a `send_unknown` y se resuelve leyendo las propuestas
  de Upwork; nunca se reintenta a ciegas.
- Texto crudo cifrado con Fernet y borrado a las 24 h, también para las fuentes
  externas. Borradores rechazados cifrados con Fernet y borrados a los 30 días.
- Correo: `smtp.env` debe tener modo `600` (lo exige `ronin check`); el envío se
  reclama de forma atómica con clave de idempotencia, no se reintenta solo y se
  bloquea un mismo destinatario durante 30 días. En `dry_run` nunca se abre una
  conexión SMTP.
- Solo se atiende el `TELEGRAM_CHAT_ID` configurado; el resto se ignora.
- Filtros duros solo con campos reales de la API: `applied`/`can_apply`,
  Connects, fecha de publicación, tier de propuestas, monto fijo y tarifa
  horaria. Un dato faltante no descarta por sí solo. La verificación de pago no
  está disponible por API: la tarjeta lo indica y el cliente se puntúa con
  `client_record` (tasa de contratación, feedback, contratos y jobs con
  contratación).
- El idioma no es un filtro local: el prompt de puntuación descarta los jobs
  que requieren un idioma distinto de inglés o español.
- Logs y auditoría sin tokens ni texto crudo.

## Tests

Todo con fakes: sin red, sin Upwork, sin Telegram, sin SMTP y sin `claude` real.
Las fuentes usan un transporte HTTP falso y el correo una clase SMTP falsa.

```sh
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

## Docker

No se construye ni se ejecuta en desarrollo. `compose.yaml` monta la config
como solo lectura, los datos como lectura/escritura y el binario de Claude Code
del host como solo lectura. El servicio corre con el uid/gid del dueño
(`RONIN_UID`/`RONIN_GID`, por defecto `1000:1000`) para poder leer los archivos
de config con modo `600`. El binario se fija por entorno
(`RONIN_CLAUDE_BINARY=/claude/claude`), así que no hace falta editar
`ronin.yaml`.

## Despliegue en el servidor

Requisitos: Docker y el binario de Claude Code como archivo en el host (por
ejemplo `/home/usuario/.local/share/claude/versions/X/claude`), y el usuario en
el grupo `docker` (sin sudo).

```sh
# 1. Directorio de datos en el host
mkdir -p ~/.local/share/ronin

# 2. Variables de entorno
cp .env.example .env
# Edita .env: CLAUDE_BINARY con la ruta absoluta del binario, y
# RONIN_UID/RONIN_GID con tu uid/gid (`id -u` / `id -g`).

# 3. data.key, una vez, con la config montada en lectura/escritura
docker compose run --rm --entrypoint ronin \
  -e RONIN_CONFIG_DIR=/config-rw \
  -v "${RONIN_CONFIG_DIR:-$HOME/.config/ronin}:/config-rw" \
  ronin init-key

# 4. Rúbrica y búsquedas en el directorio de config (modo 600)
mkdir -p "${RONIN_CONFIG_DIR:-$HOME/.config/ronin}"
install -m 600 config/rubric.yaml "${RONIN_CONFIG_DIR:-$HOME/.config/ronin}/rubric.yaml"
install -m 600 config/searches.yaml "${RONIN_CONFIG_DIR:-$HOME/.config/ronin}/searches.yaml"

# 5. Preflight: archivos, permisos, data dir, YAML, perfil y binario
docker compose run --rm --entrypoint ronin ronin check

# 6. Arrancar y ver logs
docker compose up -d --build
docker compose logs -f

# 7. Detener
docker compose stop
```

`ronin check` no contacta Upwork, Telegram ni ningún modelo: solo lee archivos,
crea y borra un temporal en el data dir, y ejecuta `claude --version` con un
límite de 10 s. Informa si el correo está configurado y falla si `smtp.env`
existe con un modo distinto de `600`. Imprime una línea en español por cada
problema y sale con código distinto de cero.

Rollback: se baja el servicio y se borra la imagen; los datos y la config quedan
intactos en el host.

```sh
docker compose down
docker image rm ronin-ronin    # o el nombre que muestre `docker images`
```

El contenedor tiene límite de 512 MB y `restart: unless-stopped`. El `HOME` del
proceso es un `tmpfs` en `/home/ronin` (se pierde al reiniciar), porque el CLI
que redacta propuestas escribe archivos temporales ahí.

## Logs

En vivo: `docker compose logs -f`. Docker rota su salida con `max-size: 5m` y
`max-file: 2`.

El archivo propio queda en `<data_dir>/logs/ronin.log` (por defecto
`~/.local/share/ronin/logs/ronin.log`), con modo `600`. Rota cada medianoche de
America/Santiago y conserva 14 días (`backupCount=14`); la app borra los
archivos más viejos por sí sola.

Se registran eventos, no contenido: búsquedas (query y conteos), ids de lead y
de job de Upwork, cambios de estado, puntajes y decisiones, motivos de descarte,
envíos en dry-run, límites de tasa y errores con traceback. Nunca se registran
títulos, descripciones, datos del cliente, cartas de presentación, prompts,
mensajes de clientes, borradores de respuesta, salida de `claude`, tokens, el
org_uid ni el chat id de Telegram. Los loggers
`httpx` y `telegram` quedan en WARNING para no imprimir URLs con el token del
bot.
