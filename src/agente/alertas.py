"""El aviso por correo cuando el agente falla.

Si el modelo no contesta (sin saldo, clave mala, el proveedor caído), al
cliente no le mandamos nada: la conversación pasa a una persona y al dueño
le llega un correo. Este módulo es el correo.

Se manda por SMTP con la biblioteca estándar, sin dependencias. Con Gmail:

    SMTP_USUARIO=tu-cuenta@gmail.com
    SMTP_CLAVE=<contraseña de aplicación de 16 letras>

La contraseña de aplicación se saca en https://myaccount.google.com/apppasswords
(hace falta tener la verificación en dos pasos activa). La clave normal de la
cuenta no sirve: Gmail la rechaza por SMTP.

El correo va a ALERTA_EMAIL; si no está, a la misma cuenta que lo manda.

**Nunca tira una excepción.** Avisar es lo secundario: si el correo falla, el
traspaso a una persona ya se hizo y no puede deshacerse por esto.
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
import threading
import time
from collections import deque
from email.message import EmailMessage

registro = logging.getLogger("agente.alertas")

# Si el proveedor se cae, fallan todos los mensajes a la vez. Sin un tope,
# eso es un correo por cliente: la casilla se llena y Gmail corta el envío.
MAXIMO_POR_HORA = 20


class AvisoPorCorreo:
    def __init__(
        self,
        usuario: str = "",
        clave: str = "",
        destino: str = "",
        servidor: str = "smtp.gmail.com",
        puerto: int = 465,
    ) -> None:
        self.usuario = (usuario or "").strip()
        # Google muestra la contraseña de aplicación en grupos de 4 con
        # espacios; pegada así también tiene que andar.
        self.clave = (clave or "").replace(" ", "").strip()
        self.destino = (destino or "").strip() or self.usuario
        self.servidor = servidor
        self.puerto = puerto
        self._enviados: deque[float] = deque()
        self._candado = threading.Lock()

    @classmethod
    def desde_entorno(cls) -> "AvisoPorCorreo":
        return cls(
            usuario=os.getenv("SMTP_USUARIO", ""),
            clave=os.getenv("SMTP_CLAVE", ""),
            destino=os.getenv("ALERTA_EMAIL", ""),
            servidor=(os.getenv("SMTP_SERVIDOR") or "smtp.gmail.com").strip(),
            puerto=int(os.getenv("SMTP_PUERTO") or 465),
        )

    @property
    def configurado(self) -> bool:
        return bool(self.usuario and self.clave and self.destino)

    def _hay_cupo(self) -> bool:
        ahora = time.monotonic()
        with self._candado:
            while self._enviados and ahora - self._enviados[0] > 3600:
                self._enviados.popleft()
            if len(self._enviados) >= MAXIMO_POR_HORA:
                return False
            self._enviados.append(ahora)
            return True

    def enviar(self, asunto: str, cuerpo: str) -> bool:
        """Manda el correo. Devuelve si salió; nunca revienta."""
        if not self.configurado:
            registro.warning(
                "Aviso sin mandar (faltan SMTP_USUARIO / SMTP_CLAVE): %s", asunto
            )
            return False

        if not self._hay_cupo():
            registro.warning("Aviso sin mandar (tope de %s por hora): %s",
                             MAXIMO_POR_HORA, asunto)
            return False

        mensaje = EmailMessage()
        mensaje["Subject"] = asunto
        mensaje["From"] = self.usuario
        mensaje["To"] = self.destino
        mensaje.set_content(cuerpo)

        try:
            if self.puerto == 465:
                with smtplib.SMTP_SSL(
                    self.servidor, self.puerto, timeout=20,
                    context=ssl.create_default_context(),
                ) as smtp:
                    smtp.login(self.usuario, self.clave)
                    smtp.send_message(mensaje)
            else:
                with smtplib.SMTP(self.servidor, self.puerto, timeout=20) as smtp:
                    if self.clave:
                        smtp.starttls(context=ssl.create_default_context())
                        smtp.login(self.usuario, self.clave)
                    smtp.send_message(mensaje)
        except Exception as e:  # noqa: BLE001
            registro.error("No se pudo mandar el aviso por correo: %s", e)
            return False

        registro.info("Aviso por correo enviado a %s: %s", self.destino, asunto)
        return True
