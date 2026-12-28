"""
Agendamiento automático de la cita de Devoluciones (DIAN).

Cuando monitor_dian.py confirma que hay citas, le pasa la página abierta a
`agendar(page)`. A partir de ahí el bot recorre el formulario paso a paso:

  1. Llena lo que ya sabe:
       - tus datos personales, que salen de secrets de GitHub (nunca del código);
       - respuestas que le diste antes por Telegram (guardadas cifradas);
       - fecha y hora: siempre la primera disponible.
  2. Si encuentra una pregunta que no sabe, te la manda por Telegram con un
     pantallazo y espera tu respuesta unos minutos con la página abierta.
     Si no alcanzas a responder, guarda la pregunta y usa tu respuesta en la
     próxima apertura.
  3. Al final confirma la cita y te manda el pantallazo de confirmación.

Reglas que el bot nunca rompe:
  - Casillas de autorización de datos, términos, condiciones o declaraciones:
    NO las marca por su cuenta. Te pregunta por Telegram en cada apertura y solo
    marca la casilla si respondes "sí" en esa misma apertura. Esa respuesta no
    se guarda para la siguiente vez.
  - Captcha o verificación de "no soy un robot": no lo intenta resolver. Te avisa
    con sonido y se detiene; esa cita la tomas tú.
  - Códigos de verificación (por ejemplo, uno que llegue a tu correo): te los
    pide en el momento y no los guarda.
  - Nada de lo que respondes ni tus datos se imprime en los logs de Actions (el
    repo es público) ni se escribe en archivos del repo. Los pantallazos del
    formulario van solo a tu Telegram y no se suben como artefactos.

Datos personales (secrets de GitHub, Settings > Secrets and variables > Actions):
  DIAN_DOC_TIPO     tipo de documento, como aparece en la lista (p. ej. "Cédula de ciudadanía" o "CC")
  DIAN_DOC_NUMERO   número de documento (si este secret no existe, el bot solo avisa y no agenda)
  DIAN_NOMBRES      nombres
  DIAN_APELLIDOS    apellidos
  DIAN_CORREO       correo electrónico
  DIAN_CELULAR      celular

Opcional:
  DIAN_AGENDAR=0       apaga el agendamiento (queda solo el aviso)
  DIAN_ESPERA_SEG      cuánto espera tu respuesta con la página abierta (default 240)
  DIAN_MAX_MIN         tiempo máximo de un intento de agendamiento (default 15)

Comandos que puedes mandarle al bot en Telegram:
  /pendientes          lista las preguntas que esperan tu respuesta
  /respuestas          lista las respuestas que el bot tiene guardadas
  /olvidar_respuestas  borra las respuestas guardadas
  /nueva_cita          permite agendar otra cita (tras agendar una, el bot no agenda otra)
Para responder una pregunta, usa "Responder" (reply) sobre el mensaje de la
pregunta. Si solo hay una pregunta pendiente, basta con escribir la respuesta.
"""
import os
import re
import json
import time
import base64
import hashlib
import pathlib
import tempfile
import datetime
import unicodedata
from zoneinfo import ZoneInfo

import requests
from cryptography.fernet import Fernet, InvalidToken

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
_CHAT_IDS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
CHAT_ID = _CHAT_IDS[0] if _CHAT_IDS else ""  # solo el primer chat (tú) responde preguntas
TZ = ZoneInfo("America/Bogota")
URL = "https://agendamiento.dian.gov.co/"

BASE = pathlib.Path(__file__).resolve().parent
ALMACEN = BASE / "agenda_dian.enc"  # cifrado; vive en el cache de Actions, no en el repo
# Pantallazos del formulario: fuera de la carpeta del repo para que nunca se suban como artefacto
SHOTS = pathlib.Path(tempfile.mkdtemp(prefix="dian_agenda_"))

ESPERA_SEG = int(os.environ.get("DIAN_ESPERA_SEG", "240"))
MAX_SEG = int(os.environ.get("DIAN_MAX_MIN", "15")) * 60

DATOS = {
    "doc_tipo": os.environ.get("DIAN_DOC_TIPO", "").strip(),
    "doc_numero": os.environ.get("DIAN_DOC_NUMERO", "").strip(),
    "nombres": os.environ.get("DIAN_NOMBRES", "").strip(),
    "apellidos": os.environ.get("DIAN_APELLIDOS", "").strip(),
    "correo": os.environ.get("DIAN_CORREO", "").strip(),
    "celular": os.environ.get("DIAN_CELULAR", "").strip(),
}
DATOS["nombre_completo"] = " ".join(v for v in (DATOS["nombres"], DATOS["apellidos"]) if v)


def habilitado() -> bool:
    return bool(TOKEN and CHAT_ID and DATOS["doc_numero"]) and os.environ.get("DIAN_AGENDAR", "1") != "0"


def log(msg: str):
    """Solo mensajes sin datos personales: los logs de un repo público son públicos."""
    print(f"[agendar] {msg}")


# ---------------- Texto ----------------
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[*:¿?¡!]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def clave(label: str) -> str:
    return norm(label)[:80]


SI = re.compile(r"^(si|s|yes|y|ok|dale|claro|acepto|autorizo|marcala|marcalo|1)$")
NO = re.compile(r"^(no|n|nop|0)$")

CONSENT = re.compile(
    r"autoriz|acepto|aceptar|terminos|condiciones|tratamiento de (mis |los )?datos|habeas"
    r"|politica de (privacidad|tratamiento|datos)|declaro|certifico|juramento|consentimiento"
)
UNA_VEZ = re.compile(r"codigo|otp|verificacion|token|contrasena|clave")
AGENDA = re.compile(r"fecha|hora|horario|franja|turno|disponib|jornada")
HORA_TXT = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d{1,2}\s?(a\.?\s?m|p\.?\s?m)\b", re.I)

# (patrón sobre la etiqueta normalizada, dato)
PERSONALES = [
    (re.compile(r"tipo (de )?(documento|identificacion)"), "doc_tipo"),
    (re.compile(r"correo|e-?mail"), "correo"),
    (re.compile(r"(numero|no\.?|nro\.?|n°|num\.?)?\s*(de )?(documento|identificacion|cedula|nit\b)"), "doc_numero"),
    (re.compile(r"celular|movil|telefono"), "celular"),
    (re.compile(r"nombres? (y|completo).*apellido|nombre completo|razon social"), "nombre_completo"),
    (re.compile(r"apellido"), "apellidos"),
    (re.compile(r"nombre"), "nombres"),
]

TIPOS_DOC = {
    "cc": "cedula de ciudadania",
    "ce": "cedula de extranjeria",
    "ti": "tarjeta de identidad",
    "pa": "pasaporte",
    "pp": "pasaporte",
    "nit": "nit",
}

BOTON_AVANCE = re.compile(
    r"^(siguiente|continuar|aceptar|agendar|confirmar|guardar|enviar|solicitar|reservar|finalizar"
    r"|programar|asignar|seleccionar|ok|listo)\b"
)
NAV_EXCLUIR = re.compile(
    r"^(inicio|salir|cancelar|volver|regresar|atras|anterior|cerrar|ayuda|menu|idioma|accesibilidad"
    r"|politica|terminos|contacto|preguntas|limpiar|borrar|x|×)\b"
)
CONFIRMADA = re.compile(
    r"(cita|solicitud|agendamiento)[^.]{0,60}(agendad|asignad|confirmad|registrad|reservad|programad)a"
    r"|(agendad|asignad|confirmad|registrad|reservad)a (exitosamente|correctamente|con exito)"
    r"|numero de (cita|radicado|confirmacion|turno)"
)
CAPTCHA_TXT = re.compile(r"no soy un robot|captcha|verifica que eres humano|verify you are human|i'?m not a robot")
CAPTCHA_SRC = re.compile(r"recaptcha|hcaptcha|turnstile|challenges\.cloudflare|captcha", re.I)


# ---------------- Telegram ----------------
class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id

    def texto(self, msg: str, silencioso=False, reply_to=None) -> int:
        data = {"chat_id": self.chat_id, "text": msg[:4000],
                "disable_notification": "true" if silencioso else "false"}
        if reply_to:
            data["reply_to_message_id"] = reply_to
        r = requests.post(f"{self.base}/sendMessage", data=data, timeout=20)
        r.raise_for_status()
        return r.json()["result"]["message_id"]

    def foto(self, path: pathlib.Path, caption: str, silencioso=False) -> int:
        with open(path, "rb") as f:
            r = requests.post(
                f"{self.base}/sendPhoto",
                data={"chat_id": self.chat_id, "caption": caption[:1000],
                      "disable_notification": "true" if silencioso else "false"},
                files={"photo": f}, timeout=40,
            )
        r.raise_for_status()
        return r.json()["result"]["message_id"]

    def updates(self, offset: int, espera: int = 0) -> list:
        r = requests.get(
            f"{self.base}/getUpdates",
            params={"offset": offset, "timeout": espera, "allowed_updates": json.dumps(["message"])},
            timeout=espera + 20,
        )
        r.raise_for_status()
        return r.json().get("result", [])


# ---------------- Almacén cifrado ----------------
class Almacen:
    """Respuestas aprendidas y preguntas pendientes.

    Se guarda cifrado (la clave sale de TELEGRAM_TOKEN) y vive en el cache de
    Actions, nunca en el repo. Si cambias el token del bot, se empieza de cero.
    """

    def __init__(self, path: pathlib.Path = ALMACEN, token: str = TOKEN):
        key = base64.urlsafe_b64encode(hashlib.sha256(b"monitor-dian/agenda:" + token.encode()).digest())
        self.f = Fernet(key)
        self.path = path
        self.d = {"respuestas": {}, "pendientes": {}, "offset": 0, "cita": None}
        try:
            self.d.update(json.loads(self.f.decrypt(path.read_bytes())))
        except FileNotFoundError:
            pass
        except (InvalidToken, ValueError):
            log("almacén ilegible (¿cambió el token?); empiezo de cero")

    def guardar(self):
        self.path.write_bytes(self.f.encrypt(json.dumps(self.d).encode()))


# ---------------- Mensajes de Javier ----------------
def procesar_mensajes(tg: Telegram, alm: Almacen, en_curso: dict, espera: int = 0) -> int:
    """Lee lo que escribiste al bot. Devuelve cuántas respuestas se recibieron.

    en_curso: respuestas válidas solo para este intento (autorizaciones, códigos,
    datos personales que falten); no se guardan.
    """
    recibidas = 0
    for up in tg.updates(alm.d["offset"], espera):
        alm.d["offset"] = up["update_id"] + 1
        m = up.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != str(CHAT_ID):
            continue  # solo cuentan tus mensajes, no los de otros destinatarios
        txt = (m.get("text") or "").strip()
        if not txt:
            continue
        if txt.startswith("/"):
            _comando(tg, alm, txt.split()[0].split("@")[0].lower())
            continue
        pend = alm.d["pendientes"]
        reply_id = (m.get("reply_to_message") or {}).get("message_id")
        k = next((k for k, p in pend.items() if p.get("msg_id") == reply_id), None) if reply_id else None
        if k is None and len(pend) == 1:
            k = next(iter(pend))
        if k is None:
            if pend:
                tg.texto("No sé a qué pregunta responde. Usa Responder (reply) sobre la pregunta.",
                         silencioso=True, reply_to=m.get("message_id"))
            continue
        p = pend.pop(k)
        if p["tipo"] in ("consentimiento", "una_vez", "personal"):
            if en_curso is None:
                tg.texto("Esa respuesta sirve solo mientras la página está abierta; te la vuelvo "
                         "a pedir en la próxima apertura.", silencioso=True)
                continue
            en_curso[k] = txt
        else:
            alm.d["respuestas"][k] = txt
        recibidas += 1
        tg.texto(f"✅ Anotado: {p['label'][:120]}", silencioso=True)
    alm.guardar()
    return recibidas


def _comando(tg: Telegram, alm: Almacen, cmd: str):
    if cmd == "/nueva_cita":
        alm.d["cita"] = None
        tg.texto("Listo: en la próxima apertura intento agendar otra cita.", silencioso=True)
    elif cmd == "/olvidar_respuestas":
        alm.d["respuestas"] = {}
        tg.texto("Borré las respuestas guardadas.", silencioso=True)
    elif cmd == "/respuestas":
        r = alm.d["respuestas"]
        tg.texto("Respuestas guardadas:\n" + "\n".join(f"• {k}: {v}" for k, v in r.items())
                 if r else "No tengo respuestas guardadas.", silencioso=True)
    elif cmd == "/pendientes":
        p = alm.d["pendientes"]
        tg.texto("Preguntas pendientes:\n" + "\n".join(f"• {v['label']}" for v in p.values())
                 if p else "No hay preguntas pendientes.", silencioso=True)


def revisar_mensajes():
    """Se llama en cada corrida: guarda tus respuestas antes de que Telegram las
    descarte (las guarda solo 24 h)."""
    if not habilitado():
        return
    alm = Almacen()
    procesar_mensajes(Telegram(TOKEN, CHAT_ID), alm, en_curso=None)


# ---------------- Lectura de la página ----------------
JS_CAMPOS = r"""
() => {
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const near = el => {
    let n = el;
    for (let i = 0; i < 4 && n; i++) {
      let p = n.previousElementSibling;
      while (p) {
        const t = txt(p.innerText);
        if (t && t.length < 160) return t;
        p = p.previousElementSibling;
      }
      n = n.parentElement;
    }
    return '';
  };
  const labelOf = el => {
    if (el.getAttribute('aria-label')) return txt(el.getAttribute('aria-label'));
    const lb = el.getAttribute('aria-labelledby');
    if (lb) {
      const t = txt(lb.split(/\s+/).map(i => document.getElementById(i)).filter(Boolean).map(e => e.innerText).join(' '));
      if (t) return t;
    }
    if (el.labels && el.labels.length) {
      const t = txt(Array.from(el.labels).map(l => l.innerText).join(' '));
      if (t) return t;
    }
    return near(el) || txt(el.getAttribute('placeholder') || el.getAttribute('title') || el.name || el.id || '');
  };
  const optLabel = el => {
    if (el.labels && el.labels.length) { const t = txt(el.labels[0].innerText); if (t) return t; }
    const p = el.parentElement; const t = p ? txt(p.innerText) : '';
    return (t && t.length < 300) ? t : (el.value || '');
  };
  const shown = el => vis(el) || (el.labels && Array.from(el.labels).some(vis)) || vis(el.parentElement);
  let i = 0; const out = []; const grupos = {};
  document.querySelectorAll('[data-md]').forEach(e => e.removeAttribute('data-md'));
  for (const el of document.querySelectorAll('input, select, textarea')) {
    if (el.disabled || el.readOnly) continue;
    const t = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'file'].includes(t)) continue;
    if (!shown(el)) continue;
    const id = String(i++); el.setAttribute('data-md', id);
    const req = el.required || el.getAttribute('aria-required') === 'true';
    if (t === 'radio') {
      const g = el.name || ('_' + id);
      if (!grupos[g]) {
        const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend');
        grupos[g] = {kind: 'radio', ids: [], options: [], label: txt(lg && lg.innerText) || near(el.parentElement || el) || g, checked: false, required: req};
        out.push(grupos[g]);
      }
      grupos[g].ids.push(id); grupos[g].options.push(optLabel(el));
      if (el.checked) grupos[g].checked = true;
    } else if (t === 'checkbox') {
      if (!el.checked) out.push({kind: 'checkbox', id, label: optLabel(el) || labelOf(el), required: req});
    } else if (el.tagName === 'SELECT') {
      const opts = Array.from(el.options);
      const sel = el.selectedOptions[0];
      const vacio = !sel || !sel.value || /seleccion|elija|escoja|--/i.test(sel.text);
      if (vacio) out.push({kind: 'select', id, label: labelOf(el), required: req,
        options: opts.map(o => txt(o.text)), values: opts.map(o => o.value), disabled: opts.map(o => o.disabled)});
    } else {
      if (!txt(el.value)) out.push({kind: el.tagName === 'TEXTAREA' ? 'textarea' : 'text', id, input: t, label: labelOf(el), required: req});
    }
  }
  return out.filter(f => f.kind !== 'radio' || !f.checked);
}
"""

JS_CLICKABLES = r"""
() => {
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const off = el => el.disabled || el.getAttribute('aria-disabled') === 'true' ||
    /disabled|inactiv|unavailable|no-?disponible|ocupad/i.test(el.className && el.className.baseVal !== undefined ? el.className.baseVal : (el.className || ''));
  document.querySelectorAll('[data-mc]').forEach(e => e.removeAttribute('data-mc'));
  const sel = 'button, a, input[type=submit], input[type=button], [role=button], [onclick], .btn, [class*="btn"], td[data-date], [class*="day"], [class*="slot"], [class*="hora"]';
  const out = []; let i = 0; const vistos = new Set();
  for (const el of document.querySelectorAll(sel)) {
    if (!vis(el)) continue;
    const t = txt(el.innerText || el.value || el.getAttribute('aria-label') || '');
    if (!t || t.length > 80) continue;
    if (vistos.has(el)) continue; vistos.add(el);
    const id = String(i++); el.setAttribute('data-mc', id);
    out.push({id, text: t, disabled: off(el), tag: el.tagName.toLowerCase()});
  }
  const h = Array.from(document.querySelectorAll('h1,h2,h3,h4,legend,.modal-title,.titulo')).filter(vis).map(e => txt(e.innerText)).filter(Boolean);
  return {items: out, heading: h.slice(-1)[0] || ''};
}
"""


def captcha(page) -> bool:
    try:
        for fr in page.frames:
            if CAPTCHA_SRC.search(fr.url or ""):
                return True
        return bool(CAPTCHA_TXT.search(norm(page.inner_text("body", timeout=5000))))
    except Exception:
        return False


def confirmada(page) -> bool:
    try:
        return bool(CONFIRMADA.search(norm(page.inner_text("body", timeout=5000))))
    except Exception:
        return False


FINAL = re.compile(r"^(confirmar|agendar|guardar|enviar|solicitar|reservar|finalizar|programar|asignar|siguiente|continuar)")


def falta_confirmar(page) -> bool:
    """True si todavía hay un botón de confirmar/agendar: el texto de 'confirmada' sería solo instrucción."""
    btn, _ = boton_avance(page)
    return bool(btn and FINAL.match(norm(btn["text"])))


def firma(page) -> str:
    try:
        t = page.inner_text("body", timeout=5000)
    except Exception:
        t = ""
    vals = page.evaluate("() => Array.from(document.querySelectorAll('input,select,textarea')).map(e => e.type==='checkbox'||e.type==='radio' ? e.checked : e.value).join('|')")
    return hashlib.sha256((page.url + t + vals).encode()).hexdigest()


def foto(page, nombre: str) -> pathlib.Path:
    p = SHOTS / f"{nombre}.png"
    try:
        page.screenshot(path=str(p), full_page=True)
    except Exception:
        pass
    return p


# ---------------- Decidir el valor de un campo ----------------
def elegir_opcion(opciones: list, respuesta: str):
    """Índice de la opción que corresponde a la respuesta (número 1..n o texto)."""
    r = norm(respuesta)
    if r.isdigit() and 1 <= int(r) <= len(opciones):
        return int(r) - 1
    r = TIPOS_DOC.get(r, r)
    ns = [norm(o) for o in opciones]
    for i, o in enumerate(ns):
        if o == r:
            return i
    for i, o in enumerate(ns):
        if r and (r in o or (o and o in r)):
            return i
    return None


def opciones_reales(f: dict) -> list:
    """Índices de opciones elegibles (sin el 'Seleccione...' ni deshabilitadas)."""
    out = []
    for i, o in enumerate(f.get("options", [])):
        if f.get("disabled") and f["disabled"][i]:
            continue
        if f["kind"] == "select" and (not f["values"][i] or re.search(r"seleccion|elija|escoja|^-+$", norm(o))):
            continue
        out.append(i)
    return out


def indice(f: dict, respuesta: str):
    """Índice (en f["options"]) de la opción elegida. Los números que te muestro
    cuentan solo las opciones elegibles."""
    reales = opciones_reales(f) or list(range(len(f["options"])))
    i = elegir_opcion([f["options"][j] for j in reales], respuesta)
    return None if i is None else reales[i]


def dato_personal(label_n: str):
    for pat, k in PERSONALES:
        if pat.search(label_n):
            return k
    return None


def clasificar(f: dict, alm: Almacen, en_curso: dict):
    """Devuelve (tipo, valor). valor None = hay que preguntarte."""
    label_n = norm(f["label"])
    k = clave(f["label"])
    if k in en_curso:
        tipo = "consentimiento" if (f["kind"] == "checkbox" and CONSENT.search(label_n)) else "en_curso"
        return tipo, en_curso[k]
    if f["kind"] in ("checkbox", "radio") and CONSENT.search(label_n):
        return "consentimiento", None  # nunca se marca sin tu "sí" en esta apertura
    if f["kind"] == "checkbox":
        if not f.get("required"):
            return "omitir", None
    if f["kind"] in ("text", "textarea") and UNA_VEZ.search(label_n):
        return "una_vez", None
    pk = dato_personal(label_n)
    if pk:
        v = DATOS.get(pk) or (DATOS["nombre_completo"] if pk == "nombres" else "")
        return ("personal", v or None)
    if AGENDA.search(label_n) and not re.search(r"nacimiento|expedicion", label_n) and f["kind"] in ("select", "radio"):
        reales = opciones_reales(f)
        if reales:
            return "agenda", f["options"][reales[0]]  # primera disponible
    if k in alm.d["respuestas"]:
        return "aprendida", alm.d["respuestas"][k]
    return "pregunta", None


def aplicar(page, f: dict, valor: str) -> bool:
    if f["kind"] in ("text", "textarea"):
        loc = page.locator(f'[data-md="{f["id"]}"]')
        loc.fill(valor)
        loc.evaluate("e => { e.dispatchEvent(new Event('change', {bubbles: true})); e.blur(); }")
        return True
    if f["kind"] == "select":
        i = indice(f, valor)
        if i is None:
            return False
        page.locator(f'[data-md="{f["id"]}"]').select_option(index=i)
        return True
    if f["kind"] == "radio":
        i = indice(f, valor)
        if i is None and SI.match(norm(valor)):  # tu "sí" a una autorización en forma de opciones
            i = next((j for j, o in enumerate(f["options"]) if re.match(r"(si|acepto|autorizo|de acuerdo)\b", norm(o))), None)
        if i is None:
            return False
        page.locator(f'[data-md="{f["ids"][i]}"]').evaluate("e => e.click()")
        return True
    if f["kind"] == "checkbox":
        if SI.match(norm(valor)):
            page.locator(f'[data-md="{f["id"]}"]').evaluate("e => { if (!e.checked) e.click(); }")
            return True
        return bool(NO.match(norm(valor)))  # "no": se deja sin marcar
    return False


# ---------------- Preguntarte ----------------
def preguntar(tg, alm, en_curso, page, preguntas: list, deadline: float) -> bool:
    """Manda las preguntas y espera tus respuestas con la página abierta.
    Devuelve True si llegaron todas."""
    shot = foto(page, f"pregunta_{int(time.time())}")
    if shot.exists():
        tg.foto(shot, "📝 Formulario DIAN abierto. Necesito tu respuesta para seguir:")
    for tipo, f in preguntas:
        k = clave(f["label"])
        if tipo == "consentimiento":
            msg = (f"☑️ La página pide marcar esta casilla:\n«{f['label'][:600]}»\n\n"
                   "¿La marco en esta apertura? Responde sí o no. (No la marco sin tu sí.)")
        elif tipo == "personal":
            msg = (f"❓ {f['label']}\nEste dato no está en los secrets. Respóndelo para esta vez "
                   "(no lo guardo); agrégalo como secret para la próxima.")
        elif tipo == "una_vez":
            msg = f"🔑 {f['label']}\nEnvíame el código (lo uso solo ahora, no lo guardo)."
        else:
            msg = f"❓ {f['label']}"
        reales = opciones_reales(f) if f["kind"] in ("select", "radio") else []
        if reales:
            msg += "\nOpciones:\n" + "\n".join(f"{n}) {f['options'][i]}" for n, i in enumerate(reales, 1))
            msg += "\nResponde con el número o el texto."
        msg += "\n\n↩️ Responde con Responder (reply) sobre este mensaje."
        mid = tg.texto(msg)
        alm.d["pendientes"][k] = {"label": f["label"][:300], "tipo": tipo, "msg_id": mid,
                                  "opciones": [f["options"][i] for i in reales]}
    alm.guardar()
    fin = min(time.time() + ESPERA_SEG, deadline)
    claves = {clave(f["label"]) for _, f in preguntas}
    while time.time() < fin:
        procesar_mensajes(tg, alm, en_curso, espera=min(25, max(1, int(fin - time.time()))))
        if not (claves & set(alm.d["pendientes"])):
            return True
    return False


# ---------------- Avance ----------------
def boton_avance(page):
    data = page.evaluate(JS_CLICKABLES)
    for it in data["items"]:
        if not it["disabled"] and BOTON_AVANCE.match(norm(it["text"])):
            return it, data
    return None, data


def opciones_de_pagina(data: dict) -> list:
    return [it for it in data["items"] if not it["disabled"] and not NAV_EXCLUIR.match(norm(it["text"]))
            and not BOTON_AVANCE.match(norm(it["text"]))]


def esperar(page):
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(1500)


def agendar(page) -> str:
    """Recorre el formulario. Devuelve: agendada | pendiente | captcha | atascado | ya_agendada | error."""
    tg = Telegram(TOKEN, CHAT_ID)
    alm = Almacen()
    en_curso: dict = {}
    inicio = time.time()
    deadline = inicio + MAX_SEG

    if alm.d.get("cita"):
        tg.texto(f"ℹ️ Ya agendé una cita el {alm.d['cita']}, así que no agendo otra. "
                 "Si quieres otra, envíame /nueva_cita.", silencioso=True)
        return "ya_agendada"

    dialogos = []

    def on_dialog(d):
        dialogos.append(d.message)
        d.accept()

    page.on("dialog", on_dialog)

    def parar(motivo: str, titulo: str, sonido=True) -> str:
        shot = foto(page, f"fin_{motivo}")
        txt = f"{titulo}\nTermina tú ahora: {URL}"
        if dialogos:
            txt += "\nÚltimo aviso de la página: " + dialogos[-1][:300]
        try:
            if shot.exists():
                tg.foto(shot, txt, silencioso=not sonido)
            else:
                tg.texto(txt, silencioso=not sonido)
        except Exception as e:
            log(f"no se pudo avisar ({type(e).__name__})")
        log(f"fin: {motivo}")
        return motivo

    try:
        tg.texto("🤖 Empiezo a llenar el formulario de la cita. Te escribo si necesito algo.", silencioso=True)
        procesar_mensajes(tg, alm, en_curso)  # por si respondiste algo hace poco

        ultima = None
        sin_cambio = 0
        paso = 0
        for paso in range(1, 41):
            if time.time() > deadline:
                return parar("atascado", "⏱️ Se acabó el tiempo y no terminé de agendar.")
            if captcha(page):
                return parar("captcha", "🛑 La página pide captcha. No lo intento resolver.")
            campos = page.evaluate(JS_CAMPOS)
            if confirmada(page) and not campos and not falta_confirmar(page):
                shot = foto(page, "confirmacion")
                alm.d["cita"] = datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
                alm.d["pendientes"] = {}
                alm.guardar()
                cap = "✅🗓️ CITA AGENDADA. Revisa el pantallazo y tu correo."
                tg.foto(shot, cap) if shot.exists() else tg.texto(cap)
                log(f"agendada en el paso {paso}")
                return "agendada"

            # 1) Llenar campos
            preguntas = []
            for f in campos:
                tipo, valor = clasificar(f, alm, en_curso)
                if tipo == "omitir":
                    continue
                if valor is not None:
                    if tipo == "consentimiento" and not SI.match(norm(valor)):
                        return parar("atascado", "🚫 Dijiste que no a una casilla de autorización; me detengo.")
                    if aplicar(page, f, valor):
                        continue
                    if tipo == "aprendida":  # tu respuesta ya no coincide con las opciones
                        alm.d["respuestas"].pop(clave(f["label"]), None)
                    tipo = "pregunta" if tipo in ("aprendida", "agenda") else tipo
                preguntas.append((tipo, f))
            if preguntas:
                log(f"paso {paso}: {len(preguntas)} pregunta(s)")
                if not preguntar(tg, alm, en_curso, page, preguntas, deadline):
                    return parar("pendiente", "⏳ No alcancé a tener tus respuestas mientras la página "
                                 "estaba abierta. Las uso en la próxima apertura.")
                continue  # vuelve a leer la página y aplica las respuestas

            # 2) Avanzar
            btn, data = boton_avance(page)
            forzar_opcion = sin_cambio > 0
            if btn and not forzar_opcion:
                log(f"paso {paso}: botón «{btn['text'][:40]}»")
                page.locator(f'[data-mc="{btn["id"]}"]').first.click()
            else:
                ops = opciones_de_pagina(data)
                if not ops:
                    return parar("atascado", "⚠️ No encontré cómo seguir en el formulario.")
                horas = [o for o in ops if HORA_TXT.search(o["text"])]
                dias = [o for o in ops if re.fullmatch(r"\d{1,2}", o["text"])]
                elegido = None
                if horas:
                    elegido = horas[0]
                elif len(dias) >= 3:
                    elegido = dias[0]
                else:
                    f = {"kind": "radio", "label": data["heading"] or "¿Qué opción elijo?",
                         "options": [o["text"] for o in ops], "ids": [o["id"] for o in ops]}
                    k = clave(f["label"])
                    r = en_curso.get(k) or alm.d["respuestas"].get(k)
                    i = indice(f, r) if r else None
                    if i is None:
                        if not preguntar(tg, alm, en_curso, page, [("pregunta", f)], deadline):
                            return parar("pendiente", "⏳ No alcancé a tener tu respuesta mientras la página "
                                         "estaba abierta. La uso en la próxima apertura.")
                        continue
                    elegido = ops[i]
                log(f"paso {paso}: opción «{elegido['text'][:40]}»")
                page.locator(f'[data-mc="{elegido["id"]}"]').first.click()
            esperar(page)

            s = firma(page)
            if s == ultima:
                sin_cambio += 1
                if sin_cambio >= 3:
                    return parar("atascado", "⚠️ El formulario no avanza (quizá un dato no es válido).")
            else:
                sin_cambio = 0
            ultima = s
        return parar("atascado", "⚠️ Demasiados pasos sin terminar.")
    except Exception as e:
        log(f"error {type(e).__name__}")  # sin detalle: podría incluir datos
        parar("error", f"⚠️ Falló el agendamiento automático: {type(e).__name__}: {str(e)[:300]}")
        raise
    finally:
        # Autorizaciones, códigos y datos de un solo uso no pasan a la próxima apertura
        alm.d["pendientes"] = {k: v for k, v in alm.d["pendientes"].items()
                               if v.get("tipo") not in ("consentimiento", "una_vez", "personal")}
        alm.guardar()
