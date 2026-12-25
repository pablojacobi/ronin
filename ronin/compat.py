"""Qué significa una configuración escrita antes de que existiera `owner:`.

Los prompts traían fijos los datos del dueño: rol, stack, horas por semana, idiomas,
tarifa mínima y descartes. Una instalación sin `owner:` en ronin.yaml conserva ese
texto byte a byte, aunque su rúbrica diga otra cosa, porque así funcionaba. Con
`owner:` nada de esto se usa: los datos salen de la configuración.

Cada clave es un marcador de ronin/prompts/*.md y los saltos de línea son parte del
texto. Estos valores no se editan: para cambiar un dato se escribe `owner:`.
"""

from __future__ import annotations

# Zona que regía si faltaba `timezone`. De ella dependen el horario de búsqueda, los
# topes diarios y los reportes: una instalación sin `owner:` la conserva.
TIMEZONE = "America/Santiago"
TIMEZONE_ORIGIN = "valor de las versiones sin owner:"

# Lo que decían los prompts sobre el origen del job cuando nadie lo indicaba.
SITE = "Upwork"
POSTING_SOURCE = "upwork"

PROMPT_VALUES = {
    "role": "un desarrollador senior",
    "letter_language": "en inglés",
    "letter_note": "",
    "milestone_example": "English milestone description",
    "subject_language": "en\n  inglés",
    "email_language": (
        "en inglés; si la publicación está en español, escríbelo en español."
    ),
    "followup_language": (
        "en inglés; si la publicación está en español, escríbelo en\n  español."
    ),
    "reply_languages": (
        ": español si escribió en\n  español, inglés si escribió en inglés"
    ),
    "larger_job": (
        "separa diagnóstico de implementación. No\n  asegures que una solución "
        "funcionará sin revisar el sistema ni regales trabajo."
    ),
    "avoid_lists": "listas de\n  tecnologías",
    "first_milestone": "entregar un prototipo verificado",
    "timeline_condition": "depende de revisar el sistema",
    "application_note": """\
"application" o
  "your application" en un anuncio puede significar el software que se va a
  construir, no la postulación; "Your application must include OAUTH2" y "Add
  Navbar at the top of your application" son "none".""",
    "filler_intro": "I am a passionate developer",
}

SCORE_VALUES = {
    "score_profile": "",
    "autonomy_max": "30",
    "autonomy_high": "24",
    "testable": "testeables",
    "tested": "comprobable con un test",
    "fit_max": "20",
    "fit_rule": """\
20 para el stack del dueño (Python/FastAPI/Django, Rails, LLM/RAG/agentes,
  integraciones de API como Shopify/Google/Microsoft 365/Slack/OAuth,
  automatización y scripts, ETL, Docker y servidores, bugs, MVPs chicos); 10 para
  otro stack mainstream con entregable verificable por tests/CI (Rust, Go, Node,
  PHP, WordPress y similares); 0 para trabajo difícil de verificar (embebido,
  videojuegos). Las mobile apps no entran en el 10: se descartan.""",
    "discard_reasons": """\
pide más de 20 h/semana o full-time;
  es presencial o con reuniones diarias fijas; no es software (diseño, redacción,
  data entry, etiquetado); requiere dispositivos físicos o presencia del dueño;
  son mobile apps (iOS, Android, React Native, Flutter); son smart contracts que
  manejan dinero; requiere un idioma distinto de inglés o español; el cliente
  prohíbe el uso de IA; tarifa efectiva menor a 45 USD/h con más de ~20 h de
  trabajo o más de una semana de plazo""",
    "bonus": """\
{
    "recurring": {"points": 0 o 5, "reason": "texto breve"},
    "spanish_speaking": {"points": 0 o 5, "reason": "texto breve"}
  }""",
    "bonus_rule": "",
}

# Bonos que el modelo recibía solo por su nombre. Siguen valiendo sin `when`.
BONUS_WITHOUT_WHEN = ("recurring", "spanish_speaking")

# Motivos de descarte de la rúbrica anterior que hoy salen de otra clave. Si el dueño
# ya declaró esa clave, el texto viejo se omite para que no la contradiga.
HOURS_REASON = "más de 20 h/semana o full-time"
LANGUAGES_REASON = "requiere un idioma distinto de inglés o español"
RATE_REASON = (
    "tarifa efectiva menor a 45 USD/h con más de ~20 h de trabajo "
    "o más de una semana de plazo"
)
