"""
ALPO DJ - software del PC (Windows)

Envia al mando por el cable USB:
  - la hora local
  - lo que esta sonando (titulo, artista, app, play/pausa, progreso)
  - las notificaciones de Windows
  - el tiempo (Open-Meteo, sin clave)
"""

import asyncio
import datetime
import json
import logging
import os
import sys
import threading
import time
import unicodedata
import urllib.request
from logging.handlers import RotatingFileHandler

import serial
import serial.tools.list_ports

VID_ESPRESSIF = 0x303A
LATITUD, LONGITUD = 37.72, -3.97
CADA_HORA_S = 30
CADA_MEDIA_S = 0.5
PING_MEDIA_S = 5
CADA_AVISOS_S = 2
CADA_TIEMPO_S = 15 * 60

# Carpeta donde guardar el registro (mando_pc.log):
#  - como .exe (PyInstaller): junto al .exe. __file__ apuntaria a una carpeta
#    temporal que se borra al cerrar.
#  - como script .py: junto al script, como siempre.
if getattr(sys, "frozen", False):
    CARPETA = os.path.dirname(sys.executable)
else:
    CARPETA = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("mando")
log.setLevel(logging.INFO)
_h = RotatingFileHandler(os.path.join(CARPETA, "mando_pc.log"), maxBytes=200_000, backupCount=1, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
log.addHandler(_h)
if sys.stdout:
    log.addHandler(logging.StreamHandler(sys.stdout))

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
    )
except Exception as e:
    MediaManager = None
    log.warning("Sin acceso a la musica de Windows: %s", e)

try:
    from winrt.windows.ui.notifications.management import (
        UserNotificationListener,
        UserNotificationListenerAccessStatus,
    )
    from winrt.windows.ui.notifications import NotificationKinds, KnownNotificationBindings
except Exception as e:
    UserNotificationListener = None
    log.warning("Sin acceso a las notificaciones: %s", e)


REEMPLAZOS = {"‘": "'", "’": "'", "“": '"', "”": '"', "«": '"', "»": '"',
              "–": "-", "—": "-", "…": "...", "•": "·"}


def limpiar(texto, max_bytes):
    """Deja solo caracteres que la pantalla sabe dibujar (Latin-1) y recorta."""
    if not texto:
        return ""
    salida = []
    for ch in str(texto):
        if ch in "\t\r\n":
            salida.append(" ")
            continue
        o = ord(ch)
        if o < 32:
            continue
        if o < 256:
            salida.append(ch)
        elif ch in REEMPLAZOS:
            salida.append(REEMPLAZOS[ch])
        else:
            salida.append(unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode())
    s = " ".join("".join(salida).split())
    while len(s.encode("utf-8")) > max_bytes:
        s = s[:-1]
    return s


def nombre_app(aumid):
    """Convierte el identificador de Windows en un nombre corto."""
    a = (aumid or "").lower()
    conocidas = {"deezer": "Deezer", "spotify": "Spotify", "chrome": "Chrome", "msedge": "Edge",
                 "firefox": "Firefox", "opera": "Opera", "brave": "Brave", "vlc": "VLC",
                 "zunemusic": "Media Player", "microsoft.media": "Media Player", "tidal": "Tidal",
                 "applemusic": "Apple Music", "itunes": "iTunes", "youtube": "YouTube"}
    for clave, nombre in conocidas.items():
        if clave in a:
            return nombre
    base = a.split("!")[0].split("\\")[-1].replace(".exe", "").split("_")[0].split(".")[-1]
    return base.capitalize()[:20]


def hora_local_epoch():
    ahora = datetime.datetime.now().astimezone()
    return int(ahora.timestamp() + ahora.utcoffset().total_seconds())


def descargar_tiempo():
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={LATITUD}&longitude={LONGITUD}"
           "&current=temperature_2m,weather_code,wind_speed_10m"
           "&daily=temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days=1")
    with urllib.request.urlopen(url, timeout=10) as r:
        d = json.load(r)
    c, dia = d["current"], d["daily"]
    return (c["temperature_2m"], dia["temperature_2m_max"][0], dia["temperature_2m_min"][0],
            c["wind_speed_10m"], int(c["weather_code"]))


class Puerto:
    def __init__(self):
        self.ser = None

    def buscar(self):
        for p in serial.tools.list_ports.comports():
            if p.vid == VID_ESPRESSIF:
                return p.device
        return None

    def abrir(self):
        dispositivo = self.buscar()
        if not dispositivo:
            return False
        try:
            s = serial.Serial()
            s.port = dispositivo
            s.baudrate = 115200
            s.timeout = 0
            s.write_timeout = 1
            s.dtr = True 
            s.rts = False
            s.open()
            self.ser = s
            log.info("Mando conectado en %s", dispositivo)
            return True
        except Exception as e:
            log.info("No se pudo abrir %s: %s", dispositivo, e)
            return False

    def cerrar(self):
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
            log.info("Puerto liberado")

    @property
    def conectado(self):
        return self.ser is not None

    def enviar(self, *campos):
        if not self.ser:
            return False
        linea = "\t".join(str(c) for c in campos) + "\n"
        try:
            self.ser.write(linea.encode("utf-8"))
            if self.ser.in_waiting:
                self.ser.read(self.ser.in_waiting)
            return True
        except Exception as e:
            log.info("Mando desconectado (%s)", e)
            self.cerrar()
            return False


async def leer_musica(manager):
    if manager is None:
        return None
    try:
        s = manager.get_current_session()
        if s is None:
            return ("9", "", "", "", 0, 0)
        props = await s.try_get_media_properties_async()
        estado = s.get_playback_info().playback_status
        sonando = estado == PlaybackStatus.PLAYING
        pos = dur = 0.0
        try:
            tl = s.get_timeline_properties()
            dur = (tl.end_time - tl.start_time).total_seconds()
            pos = (tl.position - tl.start_time).total_seconds()
            if sonando and tl.last_updated_time:
                ahora = datetime.datetime.now(datetime.timezone.utc)
                pos += max(0.0, (ahora - tl.last_updated_time).total_seconds())
            if dur <= 0 or pos > dur + 5:
                pos = dur = 0.0
        except Exception:
            pass
        return ("1" if sonando else "0",
                limpiar(props.title, 95),
                limpiar(props.artist, 63),
                limpiar(nombre_app(s.source_app_user_model_id), 23),
                f"{pos:.1f}", f"{dur:.0f}")
    except Exception as e:
        log.debug("Error leyendo la musica: %s", e)
        return None


async def preparar_avisos():
    if UserNotificationListener is None:
        return None
    try:
        listener = UserNotificationListener.current
        estado = listener.get_access_status()
        if estado != UserNotificationListenerAccessStatus.ALLOWED:
            estado = await listener.request_access_async()
        if estado != UserNotificationListenerAccessStatus.ALLOWED:
            log.warning("Windows no da permiso para leer notificaciones. Activa en Configuracion > "
                        "Privacidad y seguridad > Notificaciones el acceso de las aplicaciones.")
            return None
        return listener
    except Exception as e:
        log.warning("Las notificaciones no estan disponibles: %s", e)
        return None


async def leer_avisos(listener):
    """Devuelve lista de (id, app, titulo, texto)."""
    resultado = []
    lista = await listener.get_notifications_async(NotificationKinds.TOAST)
    for n in lista:
        try:
            try:
                app = n.app_info.display_info.display_name
            except Exception:
                app = "Aviso"
            binding = n.notification.visual.get_binding(KnownNotificationBindings.toast_generic)
            textos = [t.text for t in binding.get_text_elements()] if binding else []
            textos = [t for t in textos if t]
            if not textos:
                continue
            titulo = textos[0]
            cuerpo = " ".join(textos[1:])
            resultado.append((n.id, app, titulo, cuerpo))
        except Exception:
            continue
    return resultado


class Estado:
    def __init__(self):
        self.pausado = False
        self.salir = False
        self.conectado = False


async def principal(estado: Estado):
    puerto = Puerto()
    manager = await MediaManager.request_async() if MediaManager else None
    listener = await preparar_avisos()
    vistos = set()
    if listener:
        try:
            vistos = {a[0] for a in await leer_avisos(listener)} 
        except Exception:
            listener = None

    tiempo = None
    t_tiempo = t_hora = t_avisos = t_media = t_buscar = 0.0
    ultima_media = None

    while not estado.salir:
        ahora = time.time()

        if estado.pausado:
            puerto.cerrar()
            estado.conectado = False
            await asyncio.sleep(0.5)
            continue

        if not puerto.conectado:
            estado.conectado = False
            if ahora - t_buscar > 3:
                t_buscar = ahora
                if puerto.abrir():
                    await asyncio.sleep(1.5) 
                    t_hora = t_media = 0 
                    ultima_media = None
                    if tiempo:
                        puerto.enviar("W", *tiempo)
            await asyncio.sleep(0.5)
            continue
        estado.conectado = True

        # Hora
        if ahora - t_hora > CADA_HORA_S:
            t_hora = ahora
            puerto.enviar("T", hora_local_epoch())

        # Musica
        musica = await leer_musica(manager)
        if musica is not None:
            cambio = ultima_media is None or musica[:4] != ultima_media[:4]
            if cambio or ahora - t_media > PING_MEDIA_S:
                t_media = ahora
                ultima_media = musica
                puerto.enviar("M", *musica)
        elif ahora - t_media > PING_MEDIA_S:
            t_media = ahora
            puerto.enviar("P")

        # Notificaciones
        if listener and ahora - t_avisos > CADA_AVISOS_S:
            t_avisos = ahora
            try:
                for nid, app, titulo, texto in await leer_avisos(listener):
                    if nid in vistos:
                        continue
                    vistos.add(nid)
                    puerto.enviar("N", limpiar(app, 23), limpiar(titulo, 63), limpiar(texto, 127))
                    log.info("Aviso enviado: %s", limpiar(app, 23))
            except Exception as e:
                log.debug("Error leyendo avisos: %s", e)

        # Tiempo
        if ahora - t_tiempo > CADA_TIEMPO_S:
            t_tiempo = ahora
            try:
                tiempo = await asyncio.get_running_loop().run_in_executor(None, descargar_tiempo)
                puerto.enviar("W", *tiempo)
            except Exception as e:
                log.info("No se pudo descargar el tiempo: %s", e)
                t_tiempo = ahora - CADA_TIEMPO_S + 60

        await asyncio.sleep(CADA_MEDIA_S)

    puerto.cerrar()


def hilo_asyncio(estado):
    while not estado.salir:
        try:
            asyncio.run(principal(estado))
        except Exception as e:
            log.exception("Error inesperado, reiniciando en 5 s: %s", e)
            time.sleep(5)


def crear_icono(conectado):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    color = (0, 200, 255) if conectado else (140, 140, 140)
    d.rounded_rectangle((4, 4, 60, 60), radius=12, fill=(20, 20, 20))
    d.ellipse((14, 38, 30, 52), fill=color)
    d.rectangle((26, 14, 30, 45), fill=color)
    d.polygon([(30, 14), (50, 20), (50, 27), (30, 21)], fill=color)
    return img


_mutex = None  # se guarda aqui para que Windows no lo libere mientras el programa vive


def ya_abierto():
    """True si ya hay otra copia del programa funcionando.
    Evita que dos copias (la del arranque automatico y otra abierta a mano)
    se peleen por el puerto del mando."""
    global _mutex
    if os.name != "nt":
        return False
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _mutex = k32.CreateMutexW(None, False, "ALPO_DJ_mando_pc")
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def main():
    if ya_abierto():
        log.info("Ya hay otra copia abierta; esta se cierra.")
        return
    estado = Estado()
    threading.Thread(target=hilo_asyncio, args=(estado,), daemon=True).start()
    log.info("Mando holograma iniciado")

    try:
        import pystray
    except ImportError:
        log.info("pystray no instalado: funcionando sin icono (Ctrl+C para salir)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            estado.salir = True
        return

    def texto_estado(_):
        if estado.pausado:
            return "En pausa (puerto libre)"
        return "Mando conectado" if estado.conectado else "Buscando el mando..."

    def pausar(icono, _):
        estado.pausado = not estado.pausado
        icono.update_menu()

    def salir(icono, _):
        estado.salir = True
        icono.stop()

    icono = pystray.Icon(
        "alpo_dj", crear_icono(False), "ALPO DJ",
        menu=pystray.Menu(
            pystray.MenuItem(texto_estado, None, enabled=False),
            pystray.MenuItem("Pausar (para subir código)", pausar, checked=lambda _: estado.pausado),
            pystray.MenuItem("Salir", salir),
        ),
    )

    def refrescar_icono():
        ultimo = None
        while not estado.salir:
            if estado.conectado != ultimo:
                ultimo = estado.conectado
                icono.icon = crear_icono(ultimo)
                icono.update_menu()
            time.sleep(1)

    threading.Thread(target=refrescar_icono, daemon=True).start()
    icono.run()


if __name__ == "__main__":
    main()
