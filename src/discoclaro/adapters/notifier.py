"""Notificaciones de Windows (T2.7), con la librería `windows-toasts` (aprobada).

Solo muestra el texto que ya armó quien llama (título y mensaje, ya traducidos y
saneados); nunca decide si hay que avisar ni interpreta lo que muestra. Si Windows no
puede mostrar el aviso (sin soporte, Centro de notificaciones desactivado, entorno sin
`explorer.exe`), se registra y se sigue: que no se vea una notificación no debe tumbar
el resto del chequeo.
"""

import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import Any

if sys.platform == "win32":
    from windows_toasts import Toast, WindowsToaster
else:
    Toast = None
    WindowsToaster = None

logger = logging.getLogger(__name__)

APP_NAME = "discoclaro"

ToasterFactory = Callable[[str], Any]


def send_notification(
    title: str,
    message: str,
    *,
    application: str = APP_NAME,
    toaster_factory: ToasterFactory | None = WindowsToaster,
) -> bool:
    """Muestra una notificación nativa del sistema con `title` y `message`.

    Devuelve si se pudo mostrar. `toaster_factory` se puede inyectar para probar sin
    tocar el sistema operativo.
    """
    if sys.platform != "win32" and toaster_factory is None:
        return _send_posix_notification(title, message)
    try:
        if toaster_factory is None or Toast is None:
            return False
        toaster = toaster_factory(application)
        toaster.show_toast(Toast([title, message]))
    except Exception as error:
        logger.warning("notification not shown: %r", type(error).__name__)
        return False
    return True


def _send_posix_notification(title: str, message: str) -> bool:
    """Notificación nativa en macOS (`osascript`) o Linux (`notify-send`)."""
    try:
        if sys.platform == "darwin":
            osa = shutil.which("osascript")
            if not osa:
                return False
            env = {**os.environ, "DC_TITLE": title, "DC_MSG": message}
            script = (
                'display notification (system attribute "DC_MSG") '
                'with title (system attribute "DC_TITLE")'
            )
            res = subprocess.run(  # noqa: S603
                [osa, "-e", script],
                env=env,
                capture_output=True,
                timeout=5.0,
            )
            return res.returncode == 0
        notify = shutil.which("notify-send")
        if not notify:
            return False
        res = subprocess.run(  # noqa: S603
            [notify, "--app-name=DiscoClaro", title, message],
            capture_output=True,
            timeout=5.0,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
