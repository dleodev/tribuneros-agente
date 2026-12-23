"""El servidor que atiende WhatsApp.

Esta es la app que corre en el servidor. **No es la plataforma de pruebas**
(`web/app.py`): son dos cosas distintas y a propósito. La de pruebas es para
tu máquina, tiene la pantalla con los ajustes y no sale de localhost. Esta no
tiene pantalla: es una puerta por donde entra Chatwoot y nada más.

Lo que hace, de punta a punta:

    Chatwoot pega en POST /chatwoot/<token>
      → contestamos 200 al toque              ← esto es obligatorio
      → juntamos la ráfaga de mensajes          (buffer.py)
      → responde el agente                      (agente.py)
      → la respuesta sale por la API de Chatwoot (canales/chatwoot.py)

**Por qué el 200 sale antes de responderle a la persona.** Chatwoot espera
que el webhook conteste rápido; si tardamos lo que tarda el modelo en
pensar, da el pedido por fallado y lo reintenta — y entonces el agente
contesta dos veces lo mismo. Así que primero decimos "recibido" y recién
después pensamos la respuesta, en segundo plano.

**La seguridad es el token en la URL.** Chatwoot no firma sus webhooks (no
hay HMAC como en Meta), así que lo único que separa un mensaje de verdad de
cualquiera que descubra el dominio es que la URL tenga el token. Por eso es
largo y por eso no va en el código.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..agente import Agente
from ..alertas import AvisoPorCorreo
from ..canales.buffer import BufferDeMensajes
from ..canales.chatwoot import Chatwoot
from ..config import Config

registro = logging.getLogger("agente.webhook")


def crear_app(
    config: Config | None = None,
    agente: Agente | None = None,
    canal: Chatwoot | None = None,
    aviso: AvisoPorCorreo | None = None,
) -> FastAPI:
    """Arma el servidor.

    El agente y el canal se pueden pasar armados: es lo que hacen los tests
    para probar todo esto sin salir a internet ni gastar un token.
    """
    config = config or Config.desde_entorno()

    canal = canal or Chatwoot(
        url=config.chatwoot_url,
        token=config.chatwoot_token,
        cuenta_id=config.chatwoot_cuenta_id,
        etiqueta_humano=config.chatwoot_etiqueta_humano,
    )

    # El agente se arma una sola vez y atiende a todo el mundo. Es lo que
    # queremos: adentro tiene la conexión a Postgres, y armarlo por mensaje
    # sería abrir una conexión nueva cada vez.
    aviso = aviso or AvisoPorCorreo.desde_entorno()

    # Si el agente no se puede armar (falta la clave del modelo, por
    # ejemplo), el servidor igual arranca. Caerse sería peor: Chatwoot
    # seguiría mandando mensajes a una puerta cerrada y nadie se enteraría.
    # Así, cada mensaje pasa a una persona y llega el aviso por correo.
    error_de_arranque = ""
    if agente is None:
        if not config.api_key:
            error_de_arranque = (
                f"Falta la clave del modelo ({config.proveedor}). "
                "Cargala en las variables de entorno y redeployá."
            )
        else:
            try:
                agente = Agente(config)
            except Exception as e:  # noqa: BLE001
                error_de_arranque = f"{type(e).__name__}: {e}"
        if error_de_arranque:
            registro.error("El agente no pudo arrancar: %s", error_de_arranque)

    # Un candado por conversación. Dos personas distintas se atienden a la
    # vez sin problema, pero dos mensajes de la MISMA persona no: si se
    # respondieran en paralelo, los dos leerían la memoria en el mismo punto
    # y el segundo pisaría lo que guardó el primero.
    candados: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def responder(conversacion: str, texto: str) -> None:
        """Le pasa la ráfaga al agente y manda la respuesta por Chatwoot."""
        async with candados[conversacion]:
            registro.info("[%s] %s", conversacion, texto.replace("\n", " | ")[:200])

            # El "escribiendo..." y el agente son código bloqueante (urllib y
            # el modelo). Van a un hilo aparte para no trabar el servidor:
            # mientras este mensaje se piensa, los demás siguen entrando.
            await asyncio.to_thread(canal.escribiendo, conversacion, True)

            falla = error_de_arranque
            mensajes: list[str] = []
            if not falla:
                try:
                    # Un solo mensaje, entero. Partido en varios globos,
                    # WhatsApp a veces los entrega desordenados (llegaba el
                    # "¿en qué te ayudo?" antes que el saludo).
                    respuesta = await asyncio.to_thread(
                        agente.responder, texto, conversacion
                    )
                    mensajes = [respuesta.texto]
                except Exception as e:  # noqa: BLE001
                    falla = f"{type(e).__name__}: {e}"
                else:
                    mensajes = [m for m in mensajes if (m or "").strip()]
                    if not mensajes:
                        falla = "El modelo devolvió una respuesta vacía."

            if falla:
                # Al cliente no le llega nada: ni el error ni un "perdón". La
                # conversación pasa a una persona y al dueño le llega un
                # correo. No volteamos el servidor: una falla con una persona
                # no puede dejar sin respuesta a las demás.
                registro.error("[%s] pasa a humano: %s", conversacion, falla)
                await asyncio.to_thread(canal.escribiendo, conversacion, False)
                await _pasar_a_humano(conversacion, texto, falla)
                return

            try:
                await asyncio.to_thread(canal.enviar, conversacion, mensajes)
            except Exception as e:
                # Acá ya no hay a quién avisarle: el canal de salida es
                # justamente el que falló. Queda en los logs.
                registro.error("[%s] no se pudo enviar: %s", conversacion, e)
            finally:
                await asyncio.to_thread(canal.escribiendo, conversacion, False)

            registro.info("[%s] -> %s mensaje(s)", conversacion, len(mensajes))

    async def _pasar_a_humano(conversacion: str, texto: str, falla: str) -> None:
        nota = (
            "⚠️ El agente no pudo responder y la conversación pasó a una "
            f"persona.\nError: {falla}\n"
            f"Cuando lo resuelvas, sacá la etiqueta '{config.chatwoot_etiqueta_humano}' "
            "para que el agente vuelva a atender."
        )
        try:
            await asyncio.to_thread(canal.pasar_a_humano, conversacion, nota)
            traspaso = "La conversación quedó con la etiqueta de traspaso."
        except Exception as e:  # noqa: BLE001
            registro.error("[%s] no se pudo pasar a humano: %s", conversacion, e)
            traspaso = f"OJO: tampoco se pudo etiquetar en Chatwoot ({e})."

        enlace = (
            f"{canal.url}/app/accounts/{canal.cuenta_id}/conversations/{conversacion}"
        )
        cuerpo = (
            "El agente de WhatsApp no pudo responder un mensaje y la "
            "conversación pasó a una persona. Al cliente no se le mandó nada.\n\n"
            f"Conversación: {enlace}\n"
            f"Mensaje del cliente: {texto[:500]}\n\n"
            f"Error: {falla}\n"
            f"Modelo: {config.proveedor} / {config.modelo}\n\n"
            f"{traspaso}\n"
            "Respondele desde Chatwoot. Cuando el agente ande de nuevo, sacá "
            f"la etiqueta '{config.chatwoot_etiqueta_humano}' de la conversación."
        )
        await asyncio.to_thread(
            aviso.enviar, "⚠️ Tribuneros: el agente falló y pasó a humano", cuerpo
        )

    buffer = BufferDeMensajes(config.buffer_segundos, responder)

    @asynccontextmanager
    async def ciclo_de_vida(app: FastAPI):
        registro.info(
            "Agente escuchando - %s / %s - memoria %s - buffer %ss",
            config.proveedor,
            config.modelo,
            "Postgres" if config.modo == "produccion" else "SQLite",
            config.buffer_segundos,
        )
        if error_de_arranque:
            await asyncio.to_thread(
                aviso.enviar,
                "⚠️ Tribuneros: el agente arrancó sin modelo",
                "El agente de WhatsApp arrancó pero no puede responder:\n\n"
                f"{error_de_arranque}\n\n"
                "Mientras tanto, cada conversación nueva pasa a una persona en "
                "Chatwoot y no se le manda nada al cliente.",
            )
        yield
        # Al apagar, soltamos lo que estaba esperando. Sin esto, un deploy
        # justo en esos segundos se come la ráfaga de alguien.
        await buffer.vaciar()

    app = FastAPI(title="Agente - webhook de Chatwoot", lifespan=ciclo_de_vida)

    # -- Las rutas -------------------------------------------------------------

    @app.get("/salud")
    async def salud() -> dict:
        """Para que el servidor sepa que la app está viva.

        Coolify le pega a esto cada tanto. Si no contesta, reinicia el
        contenedor.
        """
        return {
            # "sin_modelo" contesta 200 igual: el servidor está vivo y pasa
            # todo a una persona. Si diera error, Coolify lo reiniciaría en
            # loop y los mensajes no llegarían a ningún lado.
            "estado": "sin_modelo" if error_de_arranque else "ok",
            "aviso_por_correo": aviso.configurado,
            "proveedor": config.proveedor,
            "modelo": config.modelo,
            "memoria": "postgres" if config.modo == "produccion" else "sqlite",
        }

    @app.post("/chatwoot/{token}")
    async def entrante(token: str, pedido: Request) -> JSONResponse:
        """Por acá entra todo lo que manda Chatwoot."""
        if not config.chatwoot_webhook_token or token != config.chatwoot_webhook_token:
            # Sin detalles en la respuesta: al que probó la URL no le decimos
            # si el token existe, si es corto o si le erró por una letra.
            registro.warning("Llamada con token equivocado")
            return JSONResponse({"error": "no autorizado"}, status_code=401)

        try:
            evento = await pedido.json()
        except Exception:
            return JSONResponse({"error": "esperaba JSON"}, status_code=400)

        entrante = canal.traducir(evento)

        if entrante is not None and canal.pide_reiniciar(entrante):
            # Primero se borra la memoria y se saca la etiqueta; después el
            # mensaje sigue su camino normal y el agente lo atiende de cero.
            if agente is not None:
                await asyncio.to_thread(agente.olvidar, entrante.conversacion)
            try:
                await asyncio.to_thread(
                    canal.sacar_etiqueta, entrante.conversacion, "reiniciar"
                )
            except Exception as e:  # noqa: BLE001
                registro.error("[%s] no se pudo sacar 'reiniciar': %s",
                               entrante.conversacion, e)
            registro.info("[%s] memoria borrada (etiqueta reiniciar)",
                          entrante.conversacion)
            if isinstance(entrante.datos.get("conversation"), dict):
                labels = entrante.datos["conversation"].get("labels")
                if isinstance(labels, list):
                    entrante.datos["conversation"]["labels"] = [
                        l for l in labels if str(l).strip().lower() != "reiniciar"
                    ]

        if entrante is None or not canal.deberia_responder(entrante):
            # No es un error: es la mayoría de lo que llega. Cada respuesta
            # que manda el propio agente vuelve como un evento más.
            return JSONResponse({"estado": "ignorado"})

        # Se suma a la ráfaga y contestamos ya. Lo que sigue pasa solo.
        await buffer.agregar(entrante.conversacion, entrante.texto)

        return JSONResponse({"estado": "recibido"})

    return app
