#!/usr/bin/env python3
"""
Capturador VM
=============
Aplicación de escritorio estilo GNOME (GTK 4 + Libadwaita si está disponible)
para gestionar, visualizar, capturar y grabar máquinas virtuales de libvirt
(GNOME Boxes, virt-manager, virsh...).

Diseño de la interfaz (siguiendo las GNOME HIG):
  * Barra de título: refrescar (izquierda) y, a la derecha,
    configuración (⚙) y creación de máquinas (➕).
  * Buscador para filtrar máquinas por nombre.
  * Lista protagonista con nombre, estado e indicador ⏺ de grabación.
  * Barra de acciones con botones grandes (icono + texto), en dos grupos:
    gestión de máquinas y captura/grabación.
  * Registro de operaciones plegable (oculto por defecto).

Características:
  * Selección múltiple: toda acción se aplica a las VMs seleccionadas.
  * Iniciar / apagar / forzar apagado (con protección si hay grabación).
  * Crear máquinas nuevas desde una ISO (virt-install).
  * Visor en directo SPICE/VNC con captura instantánea (Ctrl+S).
  * Capturas de pantalla (screendump → PNG) y grabación WebM (QEMU ≥ 7.1).

Requisitos (Debian/Ubuntu):
    sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-libadwaita-1 \
                     libvirt-clients virtinst imagemagick virt-viewer ffmpeg

Uso:
    python3 capturador_vm.py
"""

from __future__ import annotations

import os
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
try:
    gi.require_version("Adw", "1")
    from gi.repository import Adw  # type: ignore

    HAVE_ADW = True
except (ValueError, ImportError):
    HAVE_ADW = False

from gi.repository import Gdk, GLib, Gtk  # noqa: E402

try:
    gi.require_version("Graphene", "1.0")
    from gi.repository import Graphene  # type: ignore
except (ValueError, ImportError):  # pragma: no cover
    Graphene = None

# Nota: el visor de pantallas se abre con remote-viewer (paquete
# virt-viewer) como proceso externo. Los widgets SPICE/VNC de GTK
# (SpiceClientGtk, GtkVnc) son para GTK 3 y no pueden cargarse en un
# proceso GTK 4: "Requiring namespace 'Gtk' version '3.0', but '4.0'
# is already loaded".

JOB_ID = "capturador-vm"


def state_color(state: str) -> str:
    """Color del punto de estado de una VM (paleta de GNOME)."""
    s = state.lower()
    if "ejecuc" in s or "running" in s:
        return "#2ec27e"  # verde: en marcha
    if "paus" in s or "pause" in s:
        return "#e66100"  # naranja: pausada
    if "apag" in s or "shut off" in s or "shutoff" in s:
        return "#77767b"  # gris: apagada
    return "#3584e4"  # azul: estados transitorios (arrancando, salvada...)

# Colores de los botones de acción (paleta de GNOME): ver make_vbutton,
# que pinta el fondo dibujándolo en código (Gtk.DrawingArea) para que el
# color se vea igual en cualquier tema o escritorio.
# ----------------------------------------------------------------------------
# Utilidades de sistema
# ----------------------------------------------------------------------------
def run_cmd(cmd: list[str]) -> tuple[int, str]:
    """Ejecuta un comando y devuelve (código_salida, salida)."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except FileNotFoundError:
        return 127, f"No se encontró el ejecutable: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"Tiempo de espera agotado: {' '.join(cmd)}"


def list_vms() -> list[dict[str, str]]:
    """Devuelve la lista de VMs con nombre y estado."""
    code, out = run_cmd(["virsh", "list", "--all", "--name"])
    if code != 0:
        return []
    vms = []
    for name in out.splitlines():
        name = name.strip()
        if not name:
            continue
        _c, state = run_cmd(["virsh", "domstate", name])
        vms.append({"name": name, "state": state or "desconocido"})
    return vms


def qemu_version() -> str | None:
    """Versión de QEMU instalada (cadena cruda) o None."""
    code, out = run_cmd(["qemu-system-x86_64", "--version"])
    if code != 0:
        return None
    words = out.split()
    return words[3] if len(words) > 3 else None


def qemu_supports_record() -> bool:
    """True si QEMU >= 9.1 (soporta record-start/record-stop)."""
    ver = qemu_version()
    if not ver:
        return False
    try:
        major, minor = ver.split(".")[:2]
        return (int(major), int(minor)) >= (9, 1)
    except ValueError:
        return False


# ----------------------------------------------------------------------------
# Operaciones sobre las VMs
# ----------------------------------------------------------------------------
def screenshot(vm: str, out_dir: str) -> tuple[bool, str, list[str], str]:
    """Captura la pantalla de una VM.
    Devuelve (ok, mensaje, comandos, ruta del archivo generado)."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    png = os.path.join(out_dir, f"captura-{vm}-{stamp}.png")

    # 1) Método preferido: "virsh screenshot". Usa la API de libvirt,
    #    que recibe la imagen el propio cliente, así que los permisos
    #    del proceso qemu no estorban, y devuelve PNG directamente.
    cmd = ["virsh", "screenshot", vm, png]
    code, out = run_cmd(cmd)
    if code == 0 and os.path.exists(png):
        return True, f"[{vm}] Captura guardada: {png}", [shlex.join(cmd)], png
    cmds = [shlex.join(cmd)]

    # 2) Alternativa: screendump del monitor de QEMU. El volcado se
    #    escribe en /tmp porque el proceso qemu no puede escribir en el
    #    directorio personal del usuario.
    ppm = f"/tmp/captura-{vm}-{stamp}.ppm"
    cmd2 = ["virsh", "qemu-monitor-command", vm, "--hmp",
            f"screendump {shlex.quote(ppm)}"]
    code, out = run_cmd(cmd2)
    cmds.append(shlex.join(cmd2))
    if not os.path.exists(ppm):
        return False, (
            f"[{vm}] La captura no se generó (¿está la máquina en marcha?): {out}"
        ), cmds, ""

    # 3) Convertir PPM a PNG (ImageMagick v7 'magick' o v6 'convert')
    for tool in ("magick", "convert"):
        if shutil.which(tool) and run_cmd([tool, ppm, png])[0] == 0:
            run_cmd(["rm", "-f", ppm])
            return True, f"[{vm}] Captura guardada: {png}", cmds + [
                f"{tool} {shlex.quote(ppm)} {shlex.quote(png)}"
            ], png

    # 4) Sin ImageMagick: dejar el PPM en el directorio de destino
    dst = png[:-4] + ".ppm"
    if run_cmd(["cp", ppm, dst])[0] == 0:
        run_cmd(["rm", "-f", ppm])
        return True, (
            f"[{vm}] Captura guardada en PPM (instala imagemagick para "
            f"obtener PNG): {dst}"
        ), cmds + [f"cp {shlex.quote(ppm)} {shlex.quote(dst)}"], dst
    return True, f"[{vm}] Captura guardada (PPM): {ppm}", cmds, ppm


def record_start(vm: str, out_dir: str, fps: int) -> tuple[bool, str, str, str]:
    """Inicia la grabación de una VM. Devuelve (ok, mensaje, webm, modo).

    modos, por orden de preferencia:
      - "qmp": grabación nativa de QEMU 9.1+ (record-start).
      - "vnc": ffmpeg leyendo el VNC de la máquina (demuxer "-f vnc").
        Requiere gráficos VNC (las VMs creadas por la app lo usan,
        escuchando solo en 127.0.0.1) y el paquete ffmpeg.
      - "frames": último recurso: la app captura fotogramas con
        "virsh screenshot" y luego los monta con ffmpeg.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    webm = os.path.join(out_dir, f"grabacion-{vm}-{stamp}.webm")

    # 1) Grabación nativa de QEMU, si está disponible
    if qemu_supports_record():
        args = (
            '{"execute": "record-start", "arguments": {'
            f'"job-id": "{JOB_ID}", "format": "webm", '
            f'"filepath": "{webm}", "framerate": {fps}}}}}'
        )
        cmd = ["virsh", "qemu-monitor-command", vm, "--pretty", args]
        code, out = run_cmd(cmd)
        if code == 0 and '"error"' not in out:
            return True, f"[{vm}] Grabando → {webm}", webm, "qmp"

    # 2) VNC + ffmpeg: vídeo continuo sin tocar la interfaz
    uri = vm_display_uri(vm)
    if (
        uri
        and uri.startswith("vnc://")
        and shutil.which("ffmpeg") is not None
    ):
        return (
            True,
            f"[{vm}] Grabando vía VNC ({fps} fps) → {webm}",
            webm,
            "vnc",
        )

    # 3) Plan C: fotogramas periódicos montados con ffmpeg
    if shutil.which("ffmpeg") is None:
        return (
            False,
            f"[{vm}] Este QEMU no soporta grabación nativa (se necesita "
            "QEMU 9.1+) y falta ffmpeg para el método alternativo. "
            "Instálalo con: sudo apt install ffmpeg",
            "",
            "",
        )
    if uri and uri.startswith("spice://"):
        self_msg = (
            f"[{vm}] La máquina usa SPICE, que no permite grabar con ffmpeg. "
            "Grabando por fotogramas (para grabación continua, crea la "
            "máquina con gráficos VNC)."
        )
    else:
        self_msg = f"[{vm}] Grabando por fotogramas ({fps} fps) → {webm}"
    return True, self_msg, webm, "frames"


def record_stop(vm: str) -> tuple[bool, str]:
    """Detiene la grabación activa de una VM (modo QMP)."""
    args = f'{{"execute": "record-stop", "arguments": {{"job-id": "{JOB_ID}"}}}}'
    cmd = ["virsh", "qemu-monitor-command", vm, "--pretty", args]
    code, out = run_cmd(cmd)
    if code != 0 or '"error"' in out:
        return False, f"[{vm}] Error al detener grabación: {out}"
    return True, f"[{vm}] Grabación detenida y guardada."


def record_assemble(rec: dict) -> tuple[bool, str]:
    """Monta el WebM a partir de los fotogramas capturados (modo frames)."""
    frames = os.path.join(rec["dir"], "frame-%04d.png")
    cmd = [
        "ffmpeg", "-y",
        "-framerate", str(rec["fps"]),
        "-i", frames,
        # CRF 10: calidad alta; cpu-used 5 + deadline realtime: codificar
        # rápido para no tener la app mucho tiempo ocupada al parar
        "-c:v", "libvpx", "-crf", "10", "-b:v", "2M",
        "-deadline", "realtime", "-cpu-used", "5",
        "-pix_fmt", "yuv420p",
        rec["webm"],
    ]
    code, out = run_cmd(cmd)
    shutil.rmtree(rec["dir"], ignore_errors=True)
    if code != 0:
        return False, f"Error al montar el vídeo con ffmpeg: {out}"
    return True, f"Grabación montada y guardada: {rec['webm']}"


def vm_start(vm: str) -> tuple[bool, str, str]:
    """Arranca una VM apagada. Devuelve (ok, mensaje, comando)."""
    cmd = ["virsh", "start", vm]
    code, out = run_cmd(cmd)
    cmd_str = shlex.join(cmd)
    if code != 0:
        return False, f"[{vm}] Error al arrancar: {out}", cmd_str
    return True, f"[{vm}] Máquina arrancada.", cmd_str


def vm_shutdown(vm: str, force: bool = False) -> tuple[bool, str, str]:
    """Apaga una VM de forma limpia (ACPI) o forzada. Devuelve (ok, mensaje, comando)."""
    accion = "destroy" if force else "shutdown"
    cmd = ["virsh", accion, vm]
    code, out = run_cmd(cmd)
    cmd_str = shlex.join(cmd)
    if code != 0:
        return False, f"[{vm}] Error al apagar ({accion}): {out}", cmd_str
    if force:
        return True, f"[{vm}] Apagado forzado.", cmd_str
    return True, f"[{vm}] Apagado ACPI solicitado (el sistema se cierra con calma).", cmd_str


def vm_disk_path(vm: str) -> str | None:
    """Ruta real del disco qcow2 de una VM (primera imagen encontrada),
    consultada a libvirt en vez de suponer la carpeta por defecto."""
    _c, out = run_cmd(["virsh", "domblkdisk", vm])
    for line in out.splitlines():
        partes = line.split()
        if len(partes) >= 2 and partes[1].endswith(".qcow2"):
            return partes[1]
    return None


def vm_delete(vm: str, delete_disk: bool = False) -> tuple[bool, str, str]:
    """Elimina una VM y opcionalmente su disco qcow2.
    Devuelve (ok, mensaje, comando).

    Gestiona también las VMs transitorias (definidas solo en marcha):
    no admiten undefine, así que se apagan y desaparecen solas.
    """
    # Ruta real del disco, consultada ANTES de apagar/quitar la VM
    disco = vm_disk_path(vm) or f"/var/lib/libvirt/images/{vm}.qcow2"
    cmd_str = ""

    # 1) Si está en marcha: apagado limpio y, si no obedece en ~5 s,
    #    apagado forzado. El usuario ya confirmó el borrado completo.
    _c, state = run_cmd(["virsh", "domstate", vm])
    s = state.lower()
    if "ejecuc" in s or "running" in s:
        run_cmd(["virsh", "shutdown", vm])
        for _ in range(10):
            time.sleep(0.5)
            _c, state = run_cmd(["virsh", "domstate", vm])
            st = state.lower()
            if "ejecuc" not in st and "running" not in st:
                break
        else:
            run_cmd(["virsh", "destroy", vm])
        cmd_str += f"virsh shutdown {shlex.quote(vm)} ; "

    # 2) undefine; una VM transitoria ya no existe al apagarse, y en ese
    #    caso (o si desapareció antes) no hay nada que "undefine": no
    #    es un error, la máquina ya está eliminada.
    code, out = run_cmd(["virsh", "undefine", vm])
    cmd_str += shlex.join(["virsh", "undefine", vm])
    if "transient" in out or "failed to get domain" in out:
        msg = (
            f"[{vm}] La máquina ya no estaba definida en libvirt "
            "(transitoria apagada o eliminada antes)."
        )
    elif code != 0:
        return False, f"[{vm}] Error al eliminar: {out}", cmd_str
    else:
        msg = f"[{vm}] Máquina eliminada de libvirt."

    # 3) Borrado opcional del disco: pertenece a root/libvirt-qemu, así
    #    que se usa la API de libvirt (virsh vol-delete), que sí tiene
    #    permisos; un "rm" desde la aplicación fallaría.
    if delete_disk:
        if os.path.exists(disco):
            code, out = run_cmd(["virsh", "vol-delete", disco])
            if code == 0:
                msg += f" Disco borrado: {disco}"
                cmd_str += f" ; virsh vol-delete {shlex.quote(disco)}"
            else:
                msg += (
                    f" Aviso: no se pudo borrar el disco ({out.strip()}). "
                    f"Prueba a mano: virsh vol-delete {shlex.quote(disco)}"
                )
        else:
            msg += f" No había disco que borrar ({disco} no existe)."
    elif os.path.exists(disco):
        msg += f" El disco se conserva en {disco}."
    return True, msg, cmd_str


def vm_create(
    name: str, iso: str, ram_mb: int, disk_gb: int, vcpus: int
) -> tuple[bool, str, str]:
    """Crea una VM con virt-install y arranca su instalación.
    Devuelve (ok, mensaje, comando)."""
    # Validación previa: ¿existe ya una máquina con ese nombre?
    code, _out = run_cmd(["virsh", "domid", name])
    if code == 0:
        return (
            False,
            f"[{name}] Ya existe una máquina con ese nombre. "
            "Elige otro nombre, o elimínala antes con: "
            f"virsh undefine {name}",
            f"virsh domid {name}",
        )
    # ¿Existe ya el disco de un intento anterior sin máquina definida?
    img = f"/var/lib/libvirt/images/{name}.qcow2"
    if os.path.exists(img):
        return (
            False,
            f"[{name}] Ya existe el disco {img} (probablemente de un "
            "intento anterior). Bórralo con: rm " + img,
            f"ls -l {img}",
        )
    cmd = [
        "virt-install",
        "--connect", "qemu:///system",
        "--name", name,
        "--memory", str(ram_mb),
        "--vcpus", str(vcpus),
        "--cdrom", iso,
        "--disk", f"path={img},size={disk_gb},format=qcow2",
        "--graphics", "vnc,listen=127.0.0.1",
        "--osinfo", "detect=on,require=off",
        "--noautoconsole",
    ]
    code, out = run_cmd(cmd)
    cmd_str = " ".join(shlex.quote(c) for c in cmd)
    if code != 0:
        # Retrocompatibilidad: virt-install antiguos no entienden --osinfo
        cmd = [
            "virt-install", "--connect", "qemu:///system",
            "--name", name, "--memory", str(ram_mb),
            "--vcpus", str(vcpus), "--cdrom", iso,
            "--disk", f"path={img},size={disk_gb},format=qcow2",
            "--graphics", "vnc,listen=127.0.0.1", "--os-variant", "generic",
            "--noautoconsole",
        ]
        code, out = run_cmd(cmd)
        cmd_str = " ".join(shlex.quote(c) for c in cmd)
        if code != 0:
            return False, f"[{name}] Error al crear la VM: {out}", cmd_str
    return True, f"[{name}] VM creada e instalación arrancada.", cmd_str


def vm_display_uri(vm: str) -> str | None:
    """URI de la pantalla de la VM (spice://... o vnc://...)."""
    code, out = run_cmd(["virsh", "domdisplay", vm])
    if code == 0 and out.strip():
        return out.strip().splitlines()[0]
    return None


# ----------------------------------------------------------------------------
# Visor en vivo de la pantalla de una VM (con atajos de captura y grabación)
# ----------------------------------------------------------------------------
class VMViewerWindow(Gtk.Window):
    """Muestra la pantalla de una VM actualizándose en directo.

    No es interactivo (GTK 4 no puede incrustar los widgets VNC/SPICE,
    que son GTK 3): para usar la máquina con teclado y ratón, el botón
    "Interactuar" abre remote-viewer.

    Atajos en esta ventana:
      Ctrl+S: captura de pantalla (también durante una grabación)
      Ctrl+R: iniciar grabación
      Ctrl+T: detener grabación
    """

    def __init__(self, app: Gtk.Application, vm: str, main_win) -> None:
        super().__init__(application=app)
        self.set_title(f"Pantalla de {vm} (en vivo)")
        self.set_default_size(880, 620)
        self.vm = vm
        self.main_win = main_win

        header = Gtk.HeaderBar()
        btn_open = Gtk.Button(label="🖥 Interactuar")
        btn_open.set_tooltip_text(
            "Abrir remote-viewer para manejar la máquina con teclado y ratón"
        )
        btn_open.connect("clicked", self.on_open_interactive)
        header.pack_start(btn_open)

        self.btn_rec = Gtk.Button(label="⏺ Grabar (Ctrl+R)")
        self.btn_rec.set_tooltip_text("Iniciar o detener la grabación")
        self.btn_rec.connect("clicked", lambda *_: self.toggle_recording())
        header.pack_end(self.btn_rec)

        btn_shot = Gtk.Button(label="📸 Capturar (Ctrl+S)")
        btn_shot.set_tooltip_text("Guardar un PNG de la pantalla actual")
        btn_shot.connect("clicked", lambda *_: self.do_shot())
        header.pack_end(btn_shot)
        self.set_titlebar(header)

        # Atajos de teclado de la ventana
        ctrl = Gtk.ShortcutController()
        for key, cb in (
            (Gdk.KEY_s, self.on_key_shot),
            (Gdk.KEY_r, self.on_key_rec),
            (Gdk.KEY_t, self.on_key_stop),
        ):
            sc = Gtk.Shortcut(
                trigger=Gtk.KeyvalTrigger(
                    keyval=key,
                    modifiers=Gdk.ModifierType.CONTROL_MASK,
                ),
                action=Gtk.CallbackAction.new(cb),
            )
            ctrl.add_shortcut(sc)
        self.add_controller(ctrl)

        self.picture = Gtk.Picture()
        self.picture.set_hexpand(True)
        self.picture.set_vexpand(True)
        self.picture.set_size_request(320, 200)
        self.status = Gtk.Label(label="Conectando con la máquina…")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        box.append(self.picture)
        box.append(self.status)
        self.set_child(box)

        # Refresco en segundo plano: la captura bloquea, no puede ir
        # en el hilo de la interfaz. 2 fotogramas por segundo.
        self.stop = threading.Event()
        self.frame_file: str = ""
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

        self.connect("close-request", self.on_close)

    # ---- refresco en directo ----
    def _loop(self) -> None:
        while not self.stop.wait(0.5):
            ok, _msg, _cmds, path = screenshot(self.vm, tempfile.gettempdir())
            if ok and path:
                GLib.idle_add(self._show_frame, path)

    def _show_frame(self, path: str) -> bool:
        if self.frame_file and self.frame_file != path:
            try:
                os.remove(self.frame_file)
            except OSError:
                pass
        self.frame_file = path
        try:
            tex = Gdk.Texture.new_from_filename(path)
            self.picture.set_paintable(tex)
            self.status.set_text(
                f"Pantalla de {self.vm} — en directo (Ctrl+S capturar, "
                "Ctrl+R grabar, Ctrl+T detener)"
            )
        except Exception:  # noqa: BLE001
            self.status.set_text("Esperando la pantalla de la máquina…")
        return GLib.SOURCE_REMOVE

    def on_close(self, *_args) -> bool:
        self.stop.set()
        if self.frame_file:
            try:
                os.remove(self.frame_file)
            except OSError:
                pass
        return False  # permite el cierre normal

    # ---- acciones ----
    def do_shot(self) -> None:
        """Captura la pantalla actual (vale también durante la grabación)."""
        ok, msg, cmds, path = screenshot(self.vm, self.main_win.out_dir)
        self.main_win.log_msg(("✔ " if ok else "✖ ") + msg)
        for c in cmds:
            self.main_win.log_msg("    $ " + c)

    def toggle_recording(self) -> None:
        if self.vm in self.main_win.recordings:
            self.main_win.stop_recording(self.vm)
        else:
            self.main_win.start_recording(self.vm)
        self.update_rec_button()

    def update_rec_button(self) -> None:
        grabando = self.vm in self.main_win.recordings
        self.btn_rec.set_label(
            "⏹ Detener (Ctrl+T)" if grabando else "⏺ Grabar (Ctrl+R)"
        )

    def on_open_interactive(self, *_args) -> None:
        """Abre remote-viewer para manejar la máquina de verdad."""
        uri = vm_display_uri(self.vm)
        if not uri:
            self.main_win.log_msg(
                f"⚠ [{self.vm}] Sin URI de pantalla. ¿Está en ejecución?"
            )
            return
        if shutil.which("remote-viewer") is None:
            self.main_win.log_msg(
                f"⚠ [{self.vm}] Falta el visor. Instálalo con: "
                "sudo apt install virt-viewer"
            )
            return
        try:
            subprocess.Popen(
                ["remote-viewer", uri], start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.main_win.log_msg(f"✔ [{self.vm}] Visor interactivo abierto: {uri}")
        except OSError as exc:  # noqa: BLE001
            self.main_win.log_msg(f"✖ [{self.vm}] No se pudo abrir el visor: {exc}")

    # ---- atajos ----
    def on_key_shot(self, *_args) -> bool:
        self.do_shot()
        return True

    def on_key_rec(self, *_args) -> bool:
        if self.vm not in self.main_win.recordings:
            self.main_win.start_recording(self.vm)
            self.update_rec_button()
        return True

    def on_key_stop(self, *_args) -> bool:
        if self.vm in self.main_win.recordings:
            self.main_win.stop_recording(self.vm)
            self.update_rec_button()
        return True


# ----------------------------------------------------------------------------
# Diálogo de creación de una nueva máquina virtual
# ----------------------------------------------------------------------------
class NewVMDialog(Gtk.Dialog):
    """Asistente ligero para crear una VM a partir de una ISO:
    nombre, imagen ISO, RAM, disco y vCPUs. Al aceptar, ejecuta virt-install."""

    def __init__(self, parent: Gtk.Window, on_created) -> None:
        super().__init__(
            title="Nueva máquina virtual", transient_for=parent, modal=True
        )
        self.add_button("_Cancelar", Gtk.ResponseType.CANCEL)
        self.btn_create = self.add_button("_Crear", Gtk.ResponseType.OK)
        self.btn_create.get_style_context().add_class("suggested-action")
        self.set_default_size(460, -1)
        self.on_created = on_created

        grid = Gtk.Grid(column_spacing=8, row_spacing=10)
        grid.set_margin_top(16)
        grid.set_margin_bottom(16)
        grid.set_margin_start(16)
        grid.set_margin_end(16)
        self.get_content_area().append(grid)

        def add_label(text: str, row: int) -> None:
            lbl = Gtk.Label(label=text)
            lbl.set_halign(Gtk.Align.END)
            grid.attach(lbl, 0, row, 1, 1)

        # Nombre
        add_label("Nombre:", 0)
        self.entry_name = Gtk.Entry()
        self.entry_name.set_placeholder_text("p. ej. debian12-curso")
        self.entry_name.set_tooltip_text(
            "Identificador único de la máquina en libvirt. "
            "Sin espacios; se usará como nombre de dominio."
        )
        grid.attach(self.entry_name, 1, 0, 1, 1)

        # ISO
        add_label("Imagen ISO:", 1)
        self.btn_iso = Gtk.Button(label="Seleccionar…")
        self.btn_iso.set_tooltip_text(
            "Imagen ISO del sistema operativo a instalar "
            "(p. ej. debian-12-amd64-DVD-1.iso)"
        )
        self.iso_path: str | None = None
        self.btn_iso.connect("clicked", self.on_pick_iso)
        grid.attach(self.btn_iso, 1, 1, 1, 1)

        # RAM (MB)
        add_label("RAM (MB):", 2)
        adj_ram = Gtk.Adjustment(value=2048, lower=512, upper=32768, step_increment=512)
        self.spin_ram = Gtk.SpinButton(adjustment=adj_ram, numeric=True)
        self.spin_ram.set_tooltip_text(
            "Memoria RAM asignada a la máquina, en MB. "
            "2048 MB (2 GB) es un buen punto de partida."
        )
        grid.attach(self.spin_ram, 1, 2, 1, 1)

        # Disco (GB)
        add_label("Disco (GB):", 3)
        adj_disk = Gtk.Adjustment(value=20, lower=1, upper=512, step_increment=1)
        self.spin_disk = Gtk.SpinButton(adjustment=adj_disk, numeric=True)
        self.spin_disk.set_tooltip_text(
            "Tamaño del disco virtual qcow2 que se creará en "
            "/var/lib/libvirt/images/. El disco es thin: solo ocupa "
            "lo que realmente se usa."
        )
        grid.attach(self.spin_disk, 1, 3, 1, 1)

        # vCPUs
        add_label("Procesadores (vCPU):", 4)
        adj_cpu = Gtk.Adjustment(value=1, lower=1, upper=16, step_increment=1)
        self.spin_cpu = Gtk.SpinButton(adjustment=adj_cpu, numeric=True)
        self.spin_cpu.set_tooltip_text(
            "Número de procesadores virtuales asignados a la máquina"
        )
        grid.attach(self.spin_cpu, 1, 4, 1, 1)

        self.connect("response", self.on_response)

    def on_pick_iso(self, _btn: Gtk.Button) -> None:
        # Diálogo clásico de GTK: no depende del portal de escritorio
        # (xdg-desktop-portal), que puede faltar en Xfce y otros escritorios.
        dialog = Gtk.FileChooserDialog(
            title="Selecciona la imagen ISO",
            transient_for=self,
            action=Gtk.FileChooserAction.OPEN,
        )
        dialog.add_button("_Cancelar", Gtk.ResponseType.CANCEL)
        dialog.add_button("_Abrir", Gtk.ResponseType.ACCEPT)
        filt = Gtk.FileFilter()
        filt.set_name("Imágenes ISO")
        filt.add_pattern("*.iso")
        dialog.add_filter(filt)
        dialog.connect("response", self.on_iso_response)
        dialog.present()

    def on_iso_response(self, dialog: Gtk.FileChooserDialog, response: int) -> None:
        if response == Gtk.ResponseType.ACCEPT:
            self.iso_path = dialog.get_file().get_path()
            self.btn_iso.set_label(os.path.basename(self.iso_path or ""))
        dialog.destroy()

    def on_response(self, _dialog: Gtk.Dialog, response: int) -> None:
        if response != Gtk.ResponseType.OK:
            self.destroy()
            return
        name = self.entry_name.get_text().strip()
        if not name:
            self.on_created("✖ Pon un nombre a la máquina.")
            return
        if not self.iso_path:
            self.on_created("✖ Selecciona una imagen ISO.")
            return
        img = f"/var/lib/libvirt/images/{name}.qcow2"
        # Disco sobrante de una máquina anterior: preguntar antes de
        # borrarlo, en lugar de abortar la creación sin remedio.
        if os.path.exists(img) and self.iso_path:
            self._pend = (
                name,
                self.iso_path,
                self.spin_ram.get_value_as_int(),
                self.spin_disk.get_value_as_int(),
                self.spin_cpu.get_value_as_int(),
            )
            dlg = Gtk.MessageDialog(
                transient_for=self,
                modal=True,
                message_type=Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.YES_NO,
                text=f"Ya existe el disco:\n{img}",
                secondary_text=(
                    "¿Eliminarlo y crear la máquina desde cero? "
                    "El disco anterior se perderá."
                ),
            )
            dlg.connect("response", self.on_disk_confirm)
            dlg.present()
            return
        self.create_vm(
            name,
            self.iso_path,
            self.spin_ram.get_value_as_int(),
            self.spin_disk.get_value_as_int(),
            self.spin_cpu.get_value_as_int(),
        )

    def on_disk_confirm(self, dialog: Gtk.Dialog, response: int) -> None:
        dialog.destroy()
        if response != Gtk.ResponseType.YES or not getattr(self, "_pend", None):
            return
        name, iso, ram, disk, cpus = self._pend
        img = f"/var/lib/libvirt/images/{name}.qcow2"
        # virsh vol-delete: la API de libvirt sí tiene permisos sobre
        # /var/lib/libvirt/images (un "rm" del usuario fallaría).
        code, out = run_cmd(["virsh", "vol-delete", img])
        if code != 0:
            self.on_created(
                f"✖ No se pudo borrar el disco ({out.strip()}).\n"
                f"    $ virsh vol-delete {shlex.quote(img)}"
            )
            return
        self.on_created(f"✔ Disco anterior eliminado: {img}")
        self.create_vm(name, iso, ram, disk, cpus)

    def create_vm(self, name: str, iso: str, ram: int, disk: int, cpus: int) -> None:
        ok, msg, cmd = vm_create(name, iso, ram, disk, cpus)
        self.on_created(("✔ " if ok else "✖ ") + msg + "\n    $ " + cmd)
        if ok:
            self.destroy()
        # si falla, el diálogo se queda abierto para corregir los datos


# ----------------------------------------------------------------------------
# Interfaz gráfica
# ----------------------------------------------------------------------------
def hex_to_rgba(hexstr: str) -> Gdk.RGBA:
    """Convierte '#26a269' en un Gdk.RGBA (blanco opaco si fallara)."""
    rgba = Gdk.RGBA()
    if not rgba.parse(hexstr):
        rgba.parse("#3584e4")
    return rgba


def make_vbutton(icon: str, label: str, tooltip: str, cb, bg: str) -> Gtk.Button:
    """Botón grande: icono encima y texto debajo, fondo de color sólido.

    El fondo se pinta con un Gtk.DrawingArea dentro de un Gtk.Overlay, es
    decir, dibujado en código y NO con CSS del tema: así el color se ve
    igual en GNOME, Xfce o cualquier tema, sin depender de hojas de
    estilo. El selector U+FE0E fuerza la presentación de texto del glifo
    del icono para que el color blanco heredado se aplique de verdad.
    """
    btn = Gtk.Button()
    btn.set_tooltip_text(tooltip)
    btn.connect("clicked", cb)

    overlay = Gtk.Overlay()
    color = hex_to_rgba(bg)

    # Fondo de color: es el contenido principal del botón y marca su
    # tamaño mínimo; se expande para llenar el botón completo.
    def draw_bg(_da, snap, width, height) -> None:
        # GTK moderno pasa un Gdk.Snapshot; PyGObject antiguo pasa un
        # cairo.Context. Se pinta el fondo de color con lo que llegue.
        if hasattr(snap, "append_color"):
            snap.append_color(color, Graphene.Rect().init(0.0, 0.0, width, height))
        else:
            cr = snap
            cr.set_source_rgba(color.red, color.green, color.blue, color.alpha)
            cr.rectangle(0.0, 0.0, width, height)
            cr.fill()

    da = Gtk.DrawingArea()
    da.set_draw_func(draw_bg)
    da.set_size_request(140, 80)
    overlay.set_child(da)

    # Contenido encima del fondo: icono y texto en blanco, centrados.
    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    vbox.set_hexpand(True)
    vbox.set_valign(Gtk.Align.CENTER)
    overlay.add_overlay(vbox)

    # Tamaños en unidades Pango (1 punto = 1024): icono ~16 pt,
    # texto ~12 pt en negrita, para botones proporcionados.
    icon_lbl = Gtk.Label()
    icon_lbl.set_markup(
        f'<span foreground="#ffffff" font_size="16384">{icon}\uFE0E</span>'
    )
    icon_lbl.set_halign(Gtk.Align.CENTER)
    vbox.append(icon_lbl)
    text_lbl = Gtk.Label()
    text_lbl.set_markup(
        f'<span foreground="#ffffff" font_size="12288"><b>{label}</b></span>'
    )
    text_lbl.set_halign(Gtk.Align.CENTER)
    vbox.append(text_lbl)

    btn.set_child(overlay)
    return btn


class CapturadorVMWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app)
        self.set_title("Capturador VM")
        self.set_default_size(900, 640)

        self.recordings: dict[str, str] = {}  # vm -> archivo webm activo
        self.all_vms: list[dict[str, str]] = []  # caché de la última carga
        self.out_dir = os.path.expanduser("~/Vídeos")
        if not os.path.isdir(self.out_dir):
            self.out_dir = os.path.expanduser("~")

        # ===================== Barra de título =====================
        header = Gtk.HeaderBar()
        self.set_titlebar(header)

        btn_refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        btn_refresh.set_tooltip_text("Recargar la lista de máquinas")
        btn_refresh.connect("clicked", lambda *_: self.load_vms())
        header.pack_start(btn_refresh)

        btn_settings = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        btn_settings.set_tooltip_text("Configuración: carpeta de salida y FPS")
        btn_settings.connect("clicked", self.on_settings)
        header.pack_end(btn_settings)

        btn_new = Gtk.Button.new_from_icon_name("list-add-symbolic")
        btn_new.set_tooltip_text("Crear una máquina nueva desde una ISO")
        btn_new.connect("clicked", lambda *_: self.on_new_vm())
        header.pack_end(btn_new)

        # ===================== Cuerpo =====================
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        self.set_child(box)

        # ---- Buscador ----
        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text("Buscar máquinas por nombre…")
        self.search.set_tooltip_text(
            "Escribe para filtrar la lista por nombre. "
            "Borra el texto para ver todas las máquinas."
        )
        self.search.connect("changed", lambda *_: self.refilter())
        box.append(self.search)

        # ---- Lista de VMs (protagonista) ----
        frame_list = Gtk.Frame()
        frame_list.set_vexpand(True)
        box.append(frame_list)

        # Gtk.Stack: página con la lista y página de "sin resultados"
        self.stack_list = Gtk.Stack()
        frame_list.set_child(self.stack_list)

        scrolled = Gtk.ScrolledWindow()
        self.stack_list.add_named(scrolled, "list")

        # Lista moderna (Gtk.ListBox): filas claras con separadores y
        # selección múltiple; el buscador filtra con set_filter_func.
        self.vm_list = Gtk.ListBox()
        self.vm_list.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
        self.vm_list.set_show_separators(True)
        self.vm_list.set_filter_func(self._row_matches)
        scrolled.set_child(self.vm_list)

        # vm -> fila de la lista (para actualizar indicadores en vivo)
        self.vm_rows: dict[str, Gtk.ListBoxRow] = {}

        # Página vacía: mensaje cuando no hay máquinas o nada coincide
        self.empty_label = Gtk.Label()
        self.empty_label.set_margin_top(24)
        self.empty_label.set_margin_bottom(24)
        self.stack_list.add_named(self.empty_label, "empty")

        # ---- Barra de acciones ----
        actions_frame = Gtk.Frame()
        box.append(actions_frame)

        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        actions.set_margin_top(10)
        actions.set_margin_bottom(10)
        actions.set_margin_start(10)
        actions.set_margin_end(10)
        actions_frame.set_child(actions)

        # Fila 1: gestión de máquinas (botones centrados, tamaño natural)
        row_manage = Gtk.Box(spacing=8)
        row_manage.set_halign(Gtk.Align.CENTER)
        actions.append(row_manage)

        self.btn_start = make_vbutton(
            "▶", "Iniciar", "Arrancar las máquinas seleccionadas",
            lambda *_: self.on_action("vm_start"), bg="#26a269")
        row_manage.append(self.btn_start)

        self.btn_shutdown = make_vbutton(
            "⏻", "Apagar", "Apagado limpio (ACPI) de las seleccionadas",
            lambda *_: self.on_action("vm_shutdown"), bg="#e66100")
        row_manage.append(self.btn_shutdown)

        self.btn_force = make_vbutton(
            "⏻", "Forzar apagado", "Apagado inmediato, solo si no responde",
            lambda *_: self.on_action("vm_force"), bg="#e01b24")
        row_manage.append(self.btn_force)

        self.btn_view = make_vbutton(
            "👁", "Ver pantalla", "Ver la pantalla de la máquina en directo",
            lambda *_: self.on_action("preview"), bg="#3584e4")
        row_manage.append(self.btn_view)

        self.btn_delete = make_vbutton(
            "🗑", "Eliminar", "Eliminar las máquinas seleccionadas de libvirt "
            "(virsh undefine); los discos se conservan",
            lambda *_: self.on_action("vm_delete"), bg="#a51d2d")
        row_manage.append(self.btn_delete)

        # Fila 2: captura y grabación (botones centrados, tamaño natural)
        row_capture = Gtk.Box(spacing=8)
        row_capture.set_halign(Gtk.Align.CENTER)
        actions.append(row_capture)

        self.btn_shot = make_vbutton(
            "📸", "Capturar", "Guardar una captura PNG de las seleccionadas",
            lambda *_: self.on_action("shot"), bg="#813d9c")
        row_capture.append(self.btn_shot)

        self.btn_rec = make_vbutton(
            "⏺", "Grabar", "Iniciar la grabación de vídeo (WebM)",
            lambda *_: self.on_action("rec_start"), bg="#e01b24")
        row_capture.append(self.btn_rec)

        self.btn_stop = make_vbutton(
            "⏹", "Detener", "Detener las grabaciones en curso",
            lambda *_: self.on_action("rec_stop"), bg="#77767b")
        row_capture.append(self.btn_stop)

        self.btn_copy = make_vbutton(
            "📋", "Comandos", "Mostrar los comandos virsh equivalentes",
            lambda *_: self.on_action("dry_run"), bg="#9a9996")
        row_capture.append(self.btn_copy)

        # ---- Atajo de teclado: Ctrl+S captura las VMs seleccionadas ----
        shortcut = Gtk.Shortcut(
            trigger=Gtk.KeyvalTrigger(
                keyval=Gdk.KEY_s,
                modifiers=Gdk.ModifierType.CONTROL_MASK,
            ),
            action=Gtk.CallbackAction.new(self.on_shortcut_shot),
        )
        ctrl = Gtk.ShortcutController()
        ctrl.add_shortcut(shortcut)
        self.add_controller(ctrl)

        # ---- Registro plegable ----
        self.expander = Gtk.Expander(label="Registro de operaciones")
        self.expander.set_tooltip_text(
            "Despliega el historial de operaciones. Se abre solo "
            "cuando hay un aviso (⚠) o un error (✖)."
        )
        box.append(self.expander)

        scrolled_log = Gtk.ScrolledWindow()
        scrolled_log.set_size_request(-1, 130)
        self.expander.set_child(scrolled_log)

        self.log = Gtk.TextView()
        self.log.set_editable(False)
        self.log.set_cursor_visible(False)
        self.log.get_buffer().set_text(
            "Capturador VM listo. Selecciona una o varias máquinas y "
            "usa los botones de abajo.\n"
        )
        scrolled_log.set_child(self.log)

        self.load_vms()

    # ------------------------------------------------------------------
    def make_vm_row(self, vm: dict[str, str]) -> Gtk.ListBoxRow:
        """Crea una fila de la lista: nombre en negrita, estado con punto
        de color y marca ⏺ roja si hay grabación en curso."""
        name = GLib.markup_escape_text(vm["name"])
        state = GLib.markup_escape_text(vm["state"])
        color = state_color(vm["state"])
        row = Gtk.ListBoxRow()
        row.vm_name = vm["name"]
        row.set_tooltip_text(f"{vm['name']} — {vm['state']}")

        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hbox.set_margin_top(8)
        hbox.set_margin_bottom(8)
        hbox.set_margin_start(12)
        hbox.set_margin_end(12)
        row.set_child(hbox)

        name_lbl = Gtk.Label()
        name_lbl.set_markup(f"<b>{name}</b>")
        name_lbl.set_halign(Gtk.Align.START)
        name_lbl.set_hexpand(True)
        hbox.append(name_lbl)

        # Indicador de grabación (⏺ rojo) o hueco vacío para no bailar
        rec_lbl = Gtk.Label()
        row.rec_lbl = rec_lbl
        hbox.append(rec_lbl)
        if vm["name"] in self.recordings:
            self._paint_rec(row, True)

        state_lbl = Gtk.Label()
        state_lbl.set_markup(f'<span foreground="{color}">● {state}</span>')
        row.state_lbl = state_lbl
        hbox.append(state_lbl)
        return row

    @staticmethod
    def _paint_rec(row: Gtk.ListBoxRow, on: bool) -> None:
        """Pinta (o limpia) el indicador ⏺ de grabación de una fila."""
        row.rec_lbl.set_markup(
            '<span foreground="#e01b24">⏺</span>' if on else ""
        )

    # ------------------------------------------------------------------
    def _row_matches(self, row: Gtk.ListBoxRow) -> bool:
        """Filtro del buscador aplicado a cada fila de la lista."""
        text = self.search.get_text().strip().lower()
        return not text or text in row.vm_name.lower()

    def refilter(self) -> None:
        """Aplica el filtro del buscador y cambia a la página vacía si
        no queda ninguna fila visible."""
        self.vm_list.invalidate_filter()
        text = self.search.get_text().strip().lower()
        visible = [
            vm for vm in self.all_vms
            if not text or text in vm["name"].lower()
        ]
        if visible:
            self.stack_list.set_visible_child_name("list")
        else:
            if self.all_vms:
                self.empty_label.set_text("Ninguna máquina coincide con la búsqueda")
            else:
                self.empty_label.set_text(
                    "No hay máquinas.\n¿Está libvirtd en marcha? (systemctl status libvirtd)"
                )
            self.stack_list.set_visible_child_name("empty")

    # ------------------------------------------------------------------
    def log_msg(self, text: str) -> None:
        buf = self.log.get_buffer()
        end = buf.get_end_iter()
        buf.insert(end, text + "\n")
        # abre el registro automáticamente si hay un aviso o error
        if text.startswith("⚠") or text.startswith("✖"):
            self.expander.set_expanded(True)

    # ------------------------------------------------------------------
    def load_vms(self) -> None:
        self.all_vms = list_vms()
        # Reconstruye las filas de la lista
        for row in self.vm_rows.values():
            self.vm_list.remove(row)
        self.vm_rows.clear()
        for vm in self.all_vms:
            row = self.make_vm_row(vm)
            self.vm_rows[vm["name"]] = row
            self.vm_list.append(row)
        self.refilter()
        if not self.all_vms:
            self.log_msg("No se encontraron VMs. ¿Está libvirtd en marcha? (systemctl status libvirtd)")
            return
        self.log_msg(f"Cargadas {len(self.all_vms)} máquinas.")
        if not qemu_supports_record():
            ver = qemu_version() or "?"
            if shutil.which("ffmpeg"):
                self.log_msg(
                    f"Aviso: QEMU {ver} no soporta grabación nativa (se "
                    "necesita 9.1+); se grabará por fotogramas con ffmpeg."
                )
            else:
                self.log_msg(
                    f"Aviso: QEMU {ver} no soporta grabación nativa (se "
                    "necesita 9.1+) y falta ffmpeg: la grabación de vídeo no "
                    "estará disponible (sudo apt install ffmpeg)."
                )

    # ------------------------------------------------------------------
    def refresh_states(self) -> None:
        """Actualiza el estado mostrado de cada máquina, sin recargar la
        lista (conserva la selección y los indicadores de grabación)."""
        for vm in self.all_vms:
            _c, state = run_cmd(["virsh", "domstate", vm["name"]])
            if not state:
                continue
            vm["state"] = state
            row = self.vm_rows.get(vm["name"])
            if row is None:
                continue
            row.set_tooltip_text(f"{vm['name']} — {state}")
            color = state_color(state)
            esc = GLib.markup_escape_text(state)
            row.state_lbl.set_markup(f'<span foreground="{color}">● {esc}</span>')

    def _delayed_refresh_states(self) -> bool:
        """Refresco único retardado: el apagado ACPI tarda unos segundos."""
        self.refresh_states()
        return GLib.SOURCE_REMOVE

    def _frame_loop(self, vm: str, rec: dict) -> None:
        """Bucle de captura de fotogramas, en segundo plano para no
        bloquear la interfaz: duerme 1/fps y captura con virsh screenshot."""
        interval = 1.0 / max(1, rec["fps"])
        n = 0
        # Event.wait hace de "dormir despertando en el acto al parar"
        while not rec["stop"].wait(interval):
            n += 1
            png = os.path.join(rec["dir"], f"frame-{n:04d}.png")
            run_cmd(["virsh", "screenshot", vm, png])
        rec["frames"] = n

    def on_shortcut_shot(self, *_args) -> bool:
        """Ctrl+S: capturar la pantalla de las máquinas seleccionadas."""
        self.on_action("shot")
        return True

    def start_recording(self, vm: str, fps: int | None = None) -> None:
        """Inicia la grabación de una VM (lo usa el botón ⏺ y el visor)."""
        if fps is None:
            fps = self.spin_fps.get_value_as_int() if hasattr(self, "spin_fps") else 30
        if vm in self.recordings:
            self.log_msg(f"⚠ [{vm}] Ya hay una grabación en curso.")
            return
        ok, msg, path, mode = record_start(vm, self.out_dir, fps)
        self.log_msg(("✔ " if ok else "✖ ") + msg)
        if not ok:
            return
        rec: dict = {"webm": path, "mode": mode, "fps": fps}
        if mode == "vnc":
            uri = vm_display_uri(vm) or ""
            host = uri.split("://", 1)[1]
            rec["proc"] = subprocess.Popen(
                [
                    "ffmpeg", "-y",
                    "-f", "vnc",
                    "-framerate", str(fps),
                    "-i", host,
                    "-c:v", "libvpx", "-crf", "10", "-b:v", "2M",
                    "-deadline", "realtime", "-cpu-used", "5",
                    "-pix_fmt", "yuv420p",
                    path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        elif mode == "frames":
            rec["dir"] = tempfile.mkdtemp(prefix=f"grabacion-{vm}-")
            rec["frames"] = 0
            rec["stop"] = threading.Event()
            rec["thread"] = threading.Thread(
                target=self._frame_loop, args=(vm, rec), daemon=True
            )
            rec["thread"].start()
        self.recordings[vm] = rec
        self.set_rec_indicator(vm, True)

    def stop_recording(self, vm: str) -> None:
        """Detiene la grabación de una VM (lo usa el botón ⏹ y el visor)."""
        rec = self.recordings.pop(vm, None)
        self.set_rec_indicator(vm, False)
        if rec is None:
            # no consta grabación de la app: probar QMP por si acaso
            ok, msg = record_stop(vm)
        elif rec["mode"] == "qmp":
            ok, msg = record_stop(vm)
        elif rec["mode"] == "vnc":
            # SIGINT: ffmpeg finaliza el contenedor WebM y cierra bien
            rec["proc"].send_signal(signal.SIGINT)
            try:
                rec["proc"].wait(timeout=15)
                ok, msg = True, f"[{vm}] Grabación detenida y guardada."
            except subprocess.TimeoutExpired:  # por si se atranca
                rec["proc"].kill()
                ok, msg = True, (
                    f"[{vm}] Grabación detenida (forzada) y guardada."
                )
        else:
            rec["stop"].set()      # para el bucle de captura
            rec["thread"].join(timeout=10)
            self.log_msg(
                f"— [{vm}] Montando el vídeo ({rec['frames']} fotogramas)…"
            )
            ok, msg = record_assemble(rec)
        self.log_msg(("✔ " if ok else "✖ ") + msg)

    # ------------------------------------------------------------------
    def set_rec_indicator(self, vm: str, recording: bool) -> None:
        """Actualiza el indicador ⏺ de una VM en la lista."""
        row = self.vm_rows.get(vm)
        if row:
            self._paint_rec(row, recording)

    # ------------------------------------------------------------------
    def selected_vms(self) -> list[str]:
        return [row.vm_name for row in self.vm_list.get_selected_rows()]

    # ------------------------------------------------------------------
    def on_settings(self, _btn: Gtk.Button) -> None:
        """Popover de configuración: carpeta de salida y FPS."""
        pop = Gtk.Popover()
        pop.set_parent(_btn)

        grid = Gtk.Grid(column_spacing=8, row_spacing=10)
        grid.set_margin_top(12)
        grid.set_margin_bottom(12)
        grid.set_margin_start(12)
        grid.set_margin_end(12)
        pop.set_child(grid)

        lbl_dir = Gtk.Label(label="Carpeta de salida:")
        lbl_dir.set_halign(Gtk.Align.END)
        grid.attach(lbl_dir, 0, 0, 1, 1)
        self.btn_dir = Gtk.Button(label=self.out_dir)
        self.btn_dir.set_tooltip_text(
            "Carpeta donde se guardan las capturas PNG y las grabaciones WebM"
        )
        self.btn_dir.connect("clicked", self.on_choose_dir)
        grid.attach(self.btn_dir, 1, 0, 1, 1)

        lbl_fps = Gtk.Label(label="FPS de grabación:")
        lbl_fps.set_halign(Gtk.Align.END)
        grid.attach(lbl_fps, 0, 1, 1, 1)
        adj = Gtk.Adjustment(value=30, lower=5, upper=60, step_increment=5)
        self.spin_fps = Gtk.SpinButton(adjustment=adj, numeric=True)
        self.spin_fps.set_tooltip_text(
            "Fotogramas por segundo de la grabación de vídeo (WebM). "
            "30 fps es fluido; 15 fps reduce el tamaño del archivo."
        )
        grid.attach(self.spin_fps, 1, 1, 1, 1)

        pop.popup()

    def on_choose_dir(self, _btn: Gtk.Button) -> None:
        # Diálogo clásico de GTK: no depende del portal de escritorio
        dialog = Gtk.FileChooserDialog(
            title="Carpeta de destino",
            transient_for=self,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        dialog.add_button("_Cancelar", Gtk.ResponseType.CANCEL)
        dialog.add_button("_Aceptar", Gtk.ResponseType.ACCEPT)
        dialog.connect("response", self.on_dir_response)
        dialog.present()

    def on_dir_response(self, dialog: Gtk.FileChooserDialog, response: int) -> None:
        if response == Gtk.ResponseType.ACCEPT:
            self.out_dir = dialog.get_file().get_path()
            if hasattr(self, "btn_dir"):
                self.btn_dir.set_label(self.out_dir)
            self.log_msg(f"Carpeta de salida: {self.out_dir}")
        dialog.destroy()

    # ------------------------------------------------------------------
    def on_new_vm(self) -> None:
        """Abre el asistente de creación de una nueva VM."""

        def on_created(msg: str) -> None:
            self.log_msg(msg)
            if msg.startswith("✔"):
                self.load_vms()

        NewVMDialog(self, on_created).present()

    # ------------------------------------------------------------------
    def on_action(self, action: str) -> None:
        vms = self.selected_vms()
        if not vms:
            self.log_msg("⚠ Selecciona al menos una máquina en la lista.")
            return
        fps = self.spin_fps.get_value_as_int() if hasattr(self, "spin_fps") else 30

        for vm in vms:
            if action == "shot":
                ok, msg, cmds, _path = screenshot(vm, self.out_dir)
                self.log_msg(("✔ " if ok else "✖ ") + msg)
                for c in cmds:
                    self.log_msg("    $ " + c)
            elif action == "rec_start":
                self.start_recording(vm, fps)
            elif action == "rec_stop":
                self.stop_recording(vm)
            elif action == "preview":
                uri = vm_display_uri(vm)
                if not uri:
                    self.log_msg(
                        f"⚠ [{vm}] Sin URI de pantalla. ¿Está en ejecución y con "
                        "gráficos SPICE/VNC?"
                    )
                    continue
                win = VMViewerWindow(self.get_application(), vm, self)
                win.present()
                self.log_msg(f"— [{vm}] Visor en vivo abierto ({uri}).")
            elif action == "vm_start":
                ok, msg, cmd = vm_start(vm)
                self.log_msg(("✔ " if ok else "✖ ") + msg + "    $ " + cmd)
                if ok:
                    # Arranque: el estado pasa a "en ejecución" enseguida,
                    # pero se confirma con un refresco retardado también.
                    self.refresh_states()
                    GLib.timeout_add_seconds(3, self._delayed_refresh_states)
            elif action in ("vm_shutdown", "vm_force"):
                if vm in self.recordings:
                    self.log_msg(
                        f"⚠ [{vm}] Hay una grabación en curso. Deten la grabación "
                        "antes de apagar la máquina."
                    )
                    continue
                ok, msg, cmd = vm_shutdown(vm, force=(action == "vm_force"))
                self.log_msg(("✔ " if ok else "✖ ") + msg + "    $ " + cmd)
                if ok:
                    # El apagado ACPI (limpio) tarda unos segundos: se
                    # refresca el estado ahora y otra vez pasados 6 s.
                    self.refresh_states()
                    GLib.timeout_add_seconds(6, self._delayed_refresh_states)
            elif action == "vm_delete":
                if vm in self.recordings:
                    self.log_msg(
                        f"⚠ [{vm}] Hay una grabación en curso. Deten la grabación "
                        "antes de eliminar la máquina."
                    )
                    continue
                # Confirmación antes de eliminar: sin sustos
                dlg = Gtk.MessageDialog(
                    transient_for=self,
                    modal=True,
                    message_type=Gtk.MessageType.WARNING,
                    buttons=Gtk.ButtonsType.YES_NO,
                    text=f"¿Eliminar la máquina '{vm}'?",
                    secondary_text=(
                        "Se quitará de libvirt (virsh undefine). Marca la "
                        "casilla si además quieres borrar su disco."
                    ),
                )
                img = vm_disk_path(vm) or f"/var/lib/libvirt/images/{vm}.qcow2"
                check_disk = Gtk.CheckButton(
                    label=f"Borrar también el disco:\n{img}"
                    if os.path.exists(img)
                    else "Borrar también el disco (no existe)"
                )
                check_disk.set_active(False)
                if not os.path.exists(img):
                    check_disk.set_sensitive(False)
                check_disk.set_halign(Gtk.Align.START)
                check_disk.set_margin_top(8)
                check_disk.set_margin_bottom(8)
                dlg.get_content_area().append(check_disk)

                def on_del_response(dialog, response, vm=vm, check=check_disk) -> None:
                    borrar_disco = check.get_active()
                    dialog.destroy()
                    if response != Gtk.ResponseType.YES:
                        return
                    ok, msg, cmd = vm_delete(vm, delete_disk=borrar_disco)
                    self.log_msg(("✔ " if ok else "✖ ") + msg + "    $ " + cmd)
                    if ok:
                        self.load_vms()

                dlg.connect("response", on_del_response)
                dlg.present()
            elif action == "dry_run":
                self.log_msg(f"— Comandos equivalentes para '{vm}':")
                self.log_msg(
                    f"    virsh qemu-monitor-command {shlex.quote(vm)} --hmp "
                    f'"screendump /tmp/captura-{vm}.ppm"'
                )
                webm = self.recordings.get(vm, f"grabacion-{vm}.webm")
                self.log_msg(
                    f"    virsh qemu-monitor-command {shlex.quote(vm)} --pretty "
                    f"'{{\"execute\": \"record-start\", \"arguments\": "
                    f'{{"job-id": "{JOB_ID}", "format": "webm", '
                    f'"filepath": "{webm}", "framerate": {fps}}}}}'
                )
                self.log_msg(
                    f"    virsh qemu-monitor-command {shlex.quote(vm)} --pretty "
                    f"'{{\"execute\": \"record-stop\", \"arguments\": "
                    f'{{"job-id": "{JOB_ID}"}}}}'
                )


class CapturadorApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="es.aulasmentor.capturadorvm")

    def do_activate(self) -> None:  # type: ignore[override]
        win = CapturadorVMWindow(self)
        win.present()


def cli_capture(args: list[str]) -> int:
    """Modo comando: captura una VM sin abrir la interfaz.

    Uso: capturador-vm --capturar <vm> [carpeta]

    Pensado para atarlo a un atajo global del escritorio (p. ej. en Xfce:
    Configuración > Teclado > Atajos de aplicaciones), de modo que se
    pueda capturar aunque el foco esté en el visor (remote-viewer).
    Devuelve 0 si la captura se guardó y 1 si falló.
    """
    if len(args) < 2:
        print("Uso: capturador-vm --capturar <vm> [carpeta]")
        return 2
    vm = args[1]
    out_dir = os.path.expanduser(args[2] if len(args) > 2 else "~/Vídeos")
    if not os.path.isdir(out_dir):
        out_dir = os.path.expanduser("~")
    ok, msg, cmds, path = screenshot(vm, out_dir)
    print(("✔ " if ok else "✖ ") + msg)
    for c in cmds:
        print("    $ " + c)
    # Notificación visual del escritorio: con la miniatura de la captura
    # como icono se ve al vuelo qué se ha capturado, sin abrir nada.
    if shutil.which("notify-send"):
        notif = ["notify-send", "-a", "Capturador VM",
                 "Captura guardada ✔" if ok else "Error en la captura ✖",
                 msg]
        if ok and path:
            notif += ["-i", path]  # miniatura en la burbuja
        if ok and path:
            notif += ["-A", "Ver=ver"]  # botón "Ver" (abre la imagen)
        res = subprocess.run(notif, check=False, capture_output=True, text=True)
        if ok and path and res.stdout.strip() == "ver":
            subprocess.run(["xdg-open", path], check=False)
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--capturar":
        raise SystemExit(cli_capture(sys.argv[2:]))
    app = CapturadorApp()
    app.run([])