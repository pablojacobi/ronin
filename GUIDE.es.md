# Guía de Ronin en español

Ronin es un asistente privado para una persona freelance. Lee portales de trabajo, descarta lo
que no te sirve, puntúa el resto, redacta una propuesta y te la muestra en Telegram. Tú decides
qué se envía.

Una instalación nueva no envía nada. Para enviar hay que cambiar `mode` a `live`, y aun así cada
propuesta espera tu toque en **Confirmar**. El envío automático es otro interruptor, apagado, con
[sus condiciones](docs/operations.md#automatic-sending) (en inglés). Con
`proposal.auto_send_checks: true`, que una instalación nueva ya trae, los portales distintos de
Upwork también comprueban antes al cliente, cuántas propuestas hay y tu experiencia central. Lo que
el portal no dice deja la tarjeta esperándote. El correo no pasa por esas comprobaciones.

Esta página alcanza para empezar. El resto de la documentación está en inglés, también las páginas
que se enlazan aquí.

## Qué necesitas

- macOS o Linux, Python 3.12 o posterior y [uv](https://docs.astral.sh/uv/).
- Una cuenta de Telegram.
- Un modelo de lenguaje: una suscripción de Claude, la clave de una API (Anthropic, OpenAI,
  OpenRouter, Gemini u otra compatible) o un modelo local.
- Opcional: una cuenta de Upwork o Freelancer, y un correo para postular por esa vía.

También puedes abrir el repositorio con un asistente de IA y pedirle que configure Ronin:
[AGENTS.md](AGENTS.md) le dice cómo.

## Instalar y configurar

1. Clona el repositorio (la dirección está en el [README](README.md#quick-start)), entra en la
   carpeta y ejecuta:

   ```sh
   uv sync
   ```

2. Crea el bot: abre [@BotFather](https://t.me/BotFather), envía `/newbot` y copia el token.
   Después mándale cualquier mensaje a tu bot nuevo.

3. Responde las preguntas:

   ```sh
   uv run ronin setup
   ```

   Pide idioma, zona horaria, modelo, oficio, tarifas en dólares, portales, palabras de búsqueda
   y hechos de tu trabajo. Una propuesta solo puede afirmar lo que esté en esos hechos: escribe
   cosas ciertas que puedas mostrar. Las claves se escriben ocultas.

   Portales incluidos: Upwork, Freelancer.com, Hacker News, We Work Remotely, python.org Jobs,
   Himalayas, Jobicy, Working Nomads y Contracts Finder (contratos públicos del Reino Unido).
   `uv run ronin portals` los lista con sus claves.

4. Revisa. Cada problema viene con su solución; repite hasta que no quede ninguno:

   ```sh
   uv run ronin check
   ```

5. Si elegiste Upwork, entra con tu cuenta:

   ```sh
   uv run ronin login upwork
   ```

6. Arranca y envía `/estado` al bot:

   ```sh
   uv run ronin run
   ```

   Ctrl+C lo detiene.

7. Cuando te convenza lo que ves, pon `mode: live` en `~/.config/ronin/ronin.yaml` y reinicia.
   Para ofertar en Freelancer hace falta además tu token en `freelancer.env` y
   `bids_enabled: true` bajo `freelancer` en `searches.yaml`:
   [Freelancer](docs/setup.md#freelancer) (en inglés).

Para probar antes sin cuentas ni modelo, usa `uv run ronin demo`; solo necesita un segundo bot.
Los pasos están en [Demo](docs/setup.md#demo) (en inglés).

## Dónde queda todo

| Qué | Dónde |
| --- | --- |
| Configuración y claves | `~/.config/ronin` |
| Base de datos, registros y sesión de Upwork | `~/.local/share/ronin` |

Las claves van en archivos `.env` de la primera carpeta, con modo 600: `telegram.env`,
`claude.env` o `llm.env`, y si los usas `freelancer.env` y `smtp.env`. No las pongas en
`ronin.yaml` ni en el repositorio. Cómo se consigue cada una:
[Secrets](docs/setup.md#secrets) (en inglés).

`uv run ronin setup` nunca sobrescribe un archivo. Para cambiar algo, edítalo, ejecuta
`uv run ronin check` y reinicia.

## Uso diario

| Comando | Qué hace |
| --- | --- |
| `/buscar` | Busca ahora. Con palabras después, las busca solo en Upwork; los demás portales usan lo configurado. `/<portal>`, como `/hn`, busca solo en ese. |
| `/estado` | Modo, envíos de hoy, correo, novedades de las últimas 24 h, Connects del mes, si está en pausa y qué portales fallaron al cargar. |
| `/pausa`, `/reanudar` | Detiene los envíos, también los seguimientos por correo, y los permite otra vez. |
| `/resultado` | Como respuesta a una tarjeta, anota qué pasó: `entrevista`, `contratado`... Si el envío quedó en duda, `enviado` o `no_enviado`. |
| `/reporte` | Tasas de respuesta, entrevista y contratación. |

En cada tarjeta, **Preparar envío** muestra lo que se va a enviar, **Editar** lo cambia y
**Confirmar** lo envía una sola vez. También puedes responder a la tarjeta con tus palabras. Si
Ronin no sabe si algo se envió, te avisa y no reintenta: revísalo en el portal o en los enviados de
tu correo y ciérralo con `/resultado <id> enviado` o `/resultado <id> no_enviado`. Eso solo lo anota,
no envía nada; si no salió, te dice si puedes prepararlo otra vez o si toca postular a mano. Si dice
que un correo no se envió, no salió nada: corrige la causa y prepáralo otra vez.

Si el modelo no responde, los avisos esperan y Ronin te avisa:
[Jobs without a score](docs/operations.md#jobs-without-a-score) (en inglés).

## Copia de seguridad

```sh
uv run ronin backup
```

Deja en tu carpeta personal una copia de la configuración y los datos, sin los registros y sin
detener Ronin. Para dejarla en otro lugar, escribe la carpeta después del comando. Si Ronin usa
otras carpetas, define las mismas `RONIN_CONFIG_DIR` y `RONIN_DATA_DIR` al copiar. Contiene tus
claves: guárdala como los originales. Qué archivos devolver en cada caso, y por qué no conviene
reponer una base de datos antigua, está en
[Go back to a backup](docs/operations.md#go-back-to-a-backup) (en inglés).

## Actualizar

Si ya tienes Ronin, haz una copia, detenlo, actualiza, compara tu configuración con los
ejemplos de `config/` y ejecuta `uv run ronin check`. Los pasos y lo que cambia están en
[Update](docs/operations.md#update) (en inglés).

Si tu versión todavía no tiene `backup` (`invalid choice: 'backup'`), detén Ronin y copia las dos
carpetas a mano:

```sh
cp -Rp ~/.config/ronin ~/ronin-backup-config
cp -Rp ~/.local/share/ronin ~/ronin-backup-data
```

## Detener y desinstalar

Ctrl+C detiene Ronin si lo dejaste en una terminal. Para quitarlo del todo, detenlo, borra
`~/.config/ronin`, `~/.local/share/ronin` y la carpeta del repositorio, borra el bot con
`/deletebot` en @BotFather y retira los accesos que diste en Upwork y Freelancer. Borrar las
carpetas también borra el registro de lo que ya enviaste. Los pasos están en
[Stop and uninstall](docs/operations.md#stop-and-uninstall) (en inglés).

## Más (en inglés)

- [Configuración, clave por clave](docs/configuration.md)
- [Servicio, copias, actualización y avisos](docs/operations.md)
- [Escribir un portal](docs/portals.md)
