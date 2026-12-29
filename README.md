# Monitor DIAN – Devoluciones

Revisa cada 10 minutos si hay citas de **Videoatención > Devoluciones** (persona natural) en https://agendamiento.dian.gov.co/ y avisa por Telegram.

- **Abierto** → alerta con sonido y captura.
- **Error** → un aviso con sonido al empezar la falla y otro cuando vuelve a funcionar. La corrida queda en verde igual, para que GitHub no mande correos.
- **Mantenimiento** → si la DIAN muestra su página "EN MANTENIMIENTO", la corrida queda en verde y avisa solo al entrar y al salir.
- **Cada 6 h** (00, 06, 12, 18 hora Bogotá) → resumen silencioso con cuántas veces corrió y los resultados.

Corre en GitHub Actions. Necesita dos secrets en *Settings → Secrets and variables → Actions*: `TELEGRAM_TOKEN` y `TELEGRAM_CHAT_ID`.

Para probar: *Actions → Monitor DIAN → Run workflow*.

## Agendar la cita solo

Si creas estos secrets, cuando detecta "abierto" el bot además llena el formulario y confirma la cita (primera fecha y hora disponibles). Sin `DIAN_DOC_NUMERO` solo avisa, como antes.

| Secret | Qué va |
|---|---|
| `DIAN_DOC_TIPO` | tipo de documento, como sale en la lista (o `CC`, `CE`, `PA`) |
| `DIAN_DOC_NUMERO` | número de documento |
| `DIAN_NOMBRES` | nombres |
| `DIAN_APELLIDOS` | apellidos |
| `DIAN_CORREO` | correo |
| `DIAN_CELULAR` | celular |

Cómo funciona:
- Lo que no sabe te lo pregunta por Telegram con un pantallazo y espera tu respuesta unos minutos con la página abierta. Responde con *Responder* (reply) sobre la pregunta. Si no alcanzas, usa tu respuesta en la siguiente apertura.
- Casillas de autorización de datos, términos o declaraciones: nunca las marca solo. Te pregunta en cada apertura y solo las marca con tu "sí" en ese momento.
- Si aparece un captcha, no lo intenta: te avisa con sonido y la cita la tomas tú.
- Después de agendar una cita no agenda otra hasta que le envíes `/nueva_cita`. Otros comandos: `/pendientes`, `/respuestas`, `/olvidar_respuestas`.
- Tus datos y respuestas no se imprimen en los logs ni se guardan en el repo (es público). Las respuestas se guardan cifradas en el cache de Actions; los pantallazos del formulario van solo a tu Telegram.
- Para apagarlo sin borrar secrets: crea la variable `DIAN_AGENDAR=0` en el workflow.

Si una revisión falla, la corrida queda en verde y el aviso llega por Telegram (uno al empezar la falla y otro al recuperarse).

Nota: GitHub desactiva los workflows programados de repos públicos tras 60 días sin actividad; si pasa, vuelve a activarlo en la pestaña Actions.
