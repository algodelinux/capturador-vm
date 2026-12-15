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
  * Lista protagonista con nombre, estado (se distinguen los dominios
    transitorios) e indicador ⏺ de grabación.
  * Refresco automático de la lista cada pocos segundos, conservando
    la selección actual.
  * Barra de acciones con botones grandes (icono + texto), en dos grupos:
    gestión de máquinas y captura/grabación.
  * Registro de operaciones plegable (oculto por defecto).

Características:
  * Selección múltiple: toda acción se aplica a las VMs seleccionadas.
  * Iniciar / apagar / forzar apagado (con protección si hay grabación).
  * Crear máquinas nuevas desde una ISO (virt-install), con opción de
    dominio transitorio (desaparece al apagarse).
  * Visor en directo SPICE/VNC con captura instantánea (Ctrl+S).
  * Capturas de pantalla (screendump → PNG) y grabación WebM (QEMU ≥ 7.1).

Requisitos (Debian/Ubuntu):
    sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-libadwaita-1 \
                     libvirt-clients virtinst imagemagick \
                     gir1.2-spiceclientgtk-3.0 gir1.2-gtk-vnc-2.0

Uso:
    python3 capturador_vm.py
"""

from __future__ import annotations

import os
import shlex
import subprocess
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
    gi.require_version("SpiceClientGtk", "3.0")
    gi.require_version("SpiceClientGlib", "2.0")
    from gi.repository import SpiceClientGlib, SpiceClientGtk  # type: ignore

    HAVE_SPICE = True
except (ValueError, ImportError):
    HAVE_SPICE = False

try:
    gi.require_version("GtkVnc", "2.0")
    from gi.repository import GtkVnc  # type: ignore

    HAVE_VNC = True
except (ValueError, ImportError):
    HAVE_VNC = False

JOB_ID = "capturador-vm"

# Intervalo del refresco automático de la lista de máquinas (segundos)
AUTO_REFRESH_INTERVAL_S = 5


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


_virsh_prefix_cache: list[str] | None = None


def virsh_prefix() -> list[str]:
    """Prefijo de comando virsh con el URI de conexión adecuado.

    Las máquinas se crean con qemu:///system (igual que virt-install), así
    que la lista y las operaciones deben usar también qemu:///system;
    si el usuario no tiene acceso a ese URI se usa el por defecto de virsh.
    El resultado se cachea para no repetir la sonda en cada refresco.
    """
    global _virsh_prefix_cache
    if _virsh_prefix_cache is None:
        system = ["virsh", "--connect", "qemu:///system", "list", "--all", "--name"]
        _virsh_prefix_cache = (
            ["virsh", "--connect", "qemu:///system"]
            if run_cmd(system)[0] == 0
            else ["virsh"]
        )
    return _virsh_prefix_cache


def list_vms() -> list[dict[str, object]]:
    """Devuelve la lista de VMs con nombre, estado y persistencia.

    Un dominio transitorio (persistent=no) solo existe mientras la VM
    está en ejecución: al apagarse desaparece de la configuración de
    libvirt. Un dominio persistente sigue definido aunque esté apagado.
    """
    code, out = run_cmd([*virsh_prefix(), "list", "--all", "--name"])
    if code != 0:
        return []
    vms = []
    for name in out.splitlines():
        name = name.strip()
        if not name:
            continue
        _c, state = run_cmd([*virsh_prefix(), "domstate", name])
        persistent = True
        _c, info = run_cmd([*virsh_prefix(), "dominfo", name])
        for line in info.splitlines():
            key, _, value = line.partition(":")
            if key.strip().lower() == "persistent":
                persistent = value.strip().lower() == "yes"
                break
        vms.append(
            {"name": name, "state": state or "desconocido", "persistent": persistent}
        )
    return vms


def qemu_version() -> str | None:
    """Versión de QEMU instalada (cadena cruda) o None."""
    code, out = run_cmd(["qemu-system-x86_64", "--version"])
    if code != 0:
        return None
    words = out.split()
    return words[3] if len(words) > 3 else None


def qemu_supports_record() -> bool:
    """True si QEMU >= 7.1 (soporta record-start/record-stop)."""
    ver = qemu_version()
    if not ver:
        return False
    try:
        major, minor = ver.split(".")[:2]
        return (int(major), int(minor)) >= (7, 1)
    except ValueError:
        return False


# ----------------------------------------------------------------------------
# Operaciones sobre las VMs
# ----------------------------------------------------------------------------
def screenshot(vm: str, out_dir: str) -> tuple[bool, str, list[str]]:
    """Captura la pantalla de una VM. Devuelve (ok, mensaje, comandos)."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = os.path.join(out_dir, f"captura-{vm}-{stamp}")
    ppm = base + ".ppm"
    png = base + ".png"
    cmd = [*virsh_prefix(), "qemu-monitor-command", vm, "--hmp", f"screendump {shlex.quote(ppm)}"]
    code, out = run_cmd(cmd)
    if code != 0:
        return False, f"[{vm}] Error en screendump: {out}", [shlex.join(cmd)]
    if run_cmd(["convert", ppm, png])[0] == 0:
        run_cmd(["rm", "-f", ppm])
        return True, f"[{vm}] Captura guardada: {png}", [shlex.join(cmd), f"convert {ppm} {png}"]
    return True, f"[{vm}] Captura guardada (PPM): {ppm}", [shlex.join(cmd)]


def record_start(vm: str, out_dir: str, fps: int) -> tuple[bool, str, str]:
    """Inicia la grabación de una VM. Devuelve (ok, mensaje, archivo)."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    webm = os.path.join(out_dir, f"grabacion-{vm}-{stamp}.webm")
    args = (
        '{"execute": "record-start", "arguments": {'
        f'"job-id": "{JOB_ID}", "format": "webm", '
        f'"filepath": "{webm}", "framerate": {fps}}}}}'
    )
    cmd = [*virsh_prefix(), "qemu-monitor-command", vm, "--pretty", args]
    code, out = run_cmd(cmd)
    if code != 0 or '"error"' in out:
        return False, f"[{vm}] Error al iniciar grabación: {out}", ""
    return True, f"[{vm}] Grabando → {webm}", webm


def record_stop(vm: str) -> tuple[bool, str]:
    """Detiene la grabación activa de una VM."""
    args = f'{{"execute": "record-stop", "arguments": {{"job-id": "{JOB_ID}"}}}}'
    cmd = [*virsh_prefix(), "qemu-monitor-command", vm, "--pretty", args]
    code, out = run_cmd(cmd)
    if code != 0 or '"error"' in out:
        return False, f"[{vm}] Error al detener grabación: {out}"
    return True, f"[{vm}] Grabación detenida y guardada."


def vm_start(vm: str) -> tuple[bool, str, str]:
    """Arranca una VM apagada. Devuelve (ok, mensaje, comando)."""
    cmd = [*virsh_prefix(), "start", vm]
    code, out = run_cmd(cmd)
    cmd_str = shlex.join(cmd)
    if code != 0:
        return False, f"[{vm}] Error al arrancar: {out}", cmd_str
    return True, f"[{vm}] Máquina arrancada.", cmd_str


def vm_shutdown(vm: str, force: bool = False) -> tuple[bool, str, str]:
    """Apaga una VM de forma limpia (ACPI) o forzada. Devuelve (ok, mensaje, comando)."""
    accion = "destroy" if force else "shutdown"
    cmd = [*virsh_prefix(), accion, vm]
    code, out = run_cmd(cmd)
    cmd_str = shlex.join(cmd)
    if code != 0:
        return False, f"[{vm}] Error al apagar ({accion}): {out}", cmd_str
    if force:
        return True, f"[{vm}] Apagado forzado.", cmd_str
    return True, f"[{vm}] Apagado ACPI solicitado (el sistema se cierra con calma).", cmd_str


def vm_create(
    name: str, iso: str, ram_mb: int, disk_gb: int, vcpus: int, transient: bool = False
) -> tuple[bool, str, str]:
    """Crea una VM con virt-install y arranca su instalación.

    Si transient es True, el dominio se crea como transitorio: no queda
    definido de forma permanente en libvirt y desaparece al apagarse
    (el disco virtual sí se conserva).
    Devuelve (ok, mensaje, comando)."""
    # Validación previa: ¿existe ya una máquina con ese nombre?
    code, _out = run_cmd([*virsh_prefix(), "domid", name])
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
    transient_args = ["--transient"] if transient else []
    cmd = [
        "virt-install",
        "--connect", "qemu:///system",
        "--name", name,
        "--memory", str(ram_mb),
        "--vcpus", str(vcpus),
        "--cdrom", iso,
        "--disk", f"path={img},size={disk_gb},format=qcow2",
        "--graphics", "spice",
        "--osinfo", "detect=on,require=off",
        *transient_args,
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
            "--graphics", "spice", "--os-variant", "generic",
            *transient_args,
            "--noautoconsole",
        ]
        code, out = run_cmd(cmd)
        cmd_str = " ".join(shlex.quote(c) for c in cmd)
        if code != 0:
            return False, f"[{name}] Error al crear la VM: {out}", cmd_str
    note = " (dominio transitorio: desaparecerá al apagarse)" if transient else ""
    return True, f"[{name}] VM creada e instalación arrancada.{note}", cmd_str


def vm_display_uri(vm: str) -> str | None:
    """URI de la pantalla de la VM (spice://... o vnc://...)."""
    code, out = run_cmd([*virsh_prefix(), "domdisplay", vm])
    if code == 0 and out.strip():
        return out.strip().splitlines()[0]
    return None


# ----------------------------------------------------------------------------
# Ventana de vista previa de la pantalla de una VM
# ----------------------------------------------------------------------------
class VMPreviewWindow(Gtk.Window):
    """Muestra en directo la pantalla de una VM (SPICE o VNC) y permite
    capturar el fotograma actual con un solo clic (o Ctrl+S)."""

    def __init__(self, app: Gtk.Application, vm: str, uri: str, main_win) -> None:
        super().__init__(application=app)
        self.set_title(f"Pantalla de {vm}")
        self.set_default_size(900, 650)
        self.vm = vm
        self.uri = uri
        self.main_win = main_win

        header = Gtk.HeaderBar()
        btn_shot = Gtk.Button(
            icon_name="camera-photo-symbolic", label="Capturar ahora"
        )
        btn_shot.set_tooltip_text("Capturar el fotograma actual (Ctrl+S)")
        btn_shot.connect("clicked", self.on_capture)
        header.pack_end(btn_shot)
        self.set_titlebar(header)

        # Atajo de teclado: Ctrl+S para capturar el fotograma actual
        shortcut = Gtk.Shortcut(
            trigger=Gtk.KeyvalTrigger(
                keyval=GLib.KEY_s,
                modifiers=Gdk.ModifierType.CONTROL_MASK,
            ),
            action=Gtk.CallbackAction.new(self.on_shortcut_capture),
        )
        self.add_controller(Gtk.ShortcutController(shortcut))

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        self.set_child(box)

        scheme = uri.split("://")[0].lower()
        viewer = None
        if scheme == "spice" and HAVE_SPICE:
            try:
                session = SpiceClientGlib.Session()
                session.set_property("uri", uri)
                self.session = session
                viewer = SpiceClientGtk.Display.new(session, 0)
                session.connect()
            except Exception as exc:  # noqa: BLE001
                viewer = None
                self.main_win.log_msg(f"⚠ [{vm}] Error SPICE: {exc}")
        elif scheme == "vnc" and HAVE_VNC:
            try:
                host, port = self.parse_host_port(uri, 5900)
                viewer = GtkVnc.Display()
                viewer.set_scaling(True)
                viewer.open_host(host, str(port))
            except Exception as exc:  # noqa: BLE001
                viewer = None
                self.main_win.log_msg(f"⚠ [{vm}] Error VNC: {exc}")

        if viewer is None:
            if scheme == "spice" and not HAVE_SPICE:
                msg = "Falta el visor SPICE. Instala: gir1.2-spiceclientgtk-3.0"
            elif scheme == "vnc" and not HAVE_VNC:
                msg = "Falta el visor VNC. Instala: gir1.2-gtk-vnc-2.0"
            else:
                msg = f"No se pudo abrir el visor para: {uri}"
            viewer = Gtk.Label(label=msg)
        else:
            viewer.set_vexpand(True)
            viewer.set_hexpand(True)
            try:
                viewer.set_scaling(True)  # SPICE: ajustar al tamaño de ventana
            except AttributeError:
                pass

        box.append(viewer)

    @staticmethod
    def parse_host_port(uri: str, default_port: int) -> tuple[str, int]:
        """Extrae host y puerto de una URI vnc://host:puerto."""
        rest = uri.split("://", 1)[1]
        host, _, port = rest.partition(":")
        return host or "127.0.0.1", int(port) if port else default_port

    def on_shortcut_capture(self, *_args) -> bool:
        """Manejador del atajo Ctrl+S: captura e indica que está gestionado."""
        self.on_capture(None)
        return True  # consume la tecla, evita que llegue a la VM

    def on_capture(self, _btn: Gtk.Button) -> None:
        out_dir = self.main_win.out_dir
        ok, msg, cmds = screenshot(self.vm, out_dir)
        self.main_win.log_msg(("✔ " if ok else "✖ ") + msg)
        for c in cmds:
            self.main_win.log_msg("    $ " + c)
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK,
            text=msg,
        )
        dialog.connect("response", lambda d, *_: d.destroy())
        dialog.present()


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

        # Dominio transitorio
        self.chk_transient = Gtk.CheckButton(
            label="Máquina transitoria (desaparece al apagarse)"
        )
        self.chk_transient.set_tooltip_text(
            "Si está marcada, la máquina se crea como dominio transitorio "
            "de libvirt (--transient): no queda definida de forma "
            "permanente y desaparece al apagarse. El disco virtual "
            "sí se conserva en /var/lib/libvirt/images/."
        )
        grid.attach(self.chk_transient, 1, 5, 1, 1)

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
        ok, msg, cmd = vm_create(
            name,
            self.iso_path,
            self.spin_ram.get_value_as_int(),
            self.spin_disk.get_value_as_int(),
            self.spin_cpu.get_value_as_int(),
            transient=self.chk_transient.get_active(),
        )
        self.on_created(("✔ " if ok else "✖ ") + msg + "\n    $ " + cmd)
        if ok:
            self.destroy()
        # si falla, el diálogo se queda abierto para corregir los datos


# ----------------------------------------------------------------------------
# Interfaz gráfica
# ----------------------------------------------------------------------------
def make_vbutton(icon: str, label: str, tooltip: str, cb) -> Gtk.Button:
    """Botón grande y claro: icono del tema encima y texto debajo (estilo GNOME).

    Se usa Gtk.Image con nombre de icono del tema en lugar de un emoji:
    los emoji (👁, ⏺…) dependen de las fuentes instaladas y pueden
    mostrarse en blanco.
    """
    btn = Gtk.Button()
    btn.set_tooltip_text(tooltip)
    btn.connect("clicked", cb)
    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    vbox.set_margin_top(8)
    vbox.set_margin_bottom(8)
    vbox.set_margin_start(12)
    vbox.set_margin_end(12)
    icon_img = Gtk.Image.new_from_icon_name(icon)
    icon_img.set_pixel_size(32)
    icon_img.set_halign(Gtk.Align.CENTER)
    vbox.append(icon_img)
    text_lbl = Gtk.Label(label=label)
    text_lbl.set_halign(Gtk.Align.CENTER)
    vbox.append(text_lbl)
    btn.set_child(vbox)
    return btn


class CapturadorVMWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app)
        self.set_title("Capturador VM")
        self.set_default_size(720, 640)

        self.recordings: dict[str, str] = {}  # vm -> archivo webm activo
        self.previews: list[Gtk.Window] = []  # ventanas de vista previa abiertas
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

        scrolled = Gtk.ScrolledWindow()
        frame_list.set_child(scrolled)

        self.store = Gtk.ListStore(str, str, str)
        self.filter = self.store.filter_new()
        self.filter.set_visible_func(self._visible)
        self.tree = Gtk.TreeView(model=self.filter)
        self.tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)

        col_name = Gtk.TreeViewColumn("Máquina virtual", Gtk.CellRendererText(), text=0)
        col_name.set_expand(True)
        self.tree.append_column(col_name)
        col_state = Gtk.TreeViewColumn("Estado", Gtk.CellRendererText(), text=1)
        self.tree.append_column(col_state)

        # Indicador de grabación: ⏺ rojo en las VMs que se están grabando
        rec_renderer = Gtk.CellRendererText()

        def paint_rec(_col, cell, model, itr):
            if model.get_value(itr, 2):
                cell.set_property("foreground", "#e01b24")
            else:
                cell.set_property("foreground", "#77767b")

        col_rec = Gtk.TreeViewColumn("Grabando", rec_renderer, text=2)
        col_rec.set_cell_data_func(rec_renderer, paint_rec)
        self.tree.append_column(col_rec)

        scrolled.set_child(self.tree)
        self.tree.set_vexpand(True)

        # Tooltip por fila: nombre, estado y si está grabando
        self.tree.set_has_tooltip(True)
        self.tree.connect("query-tooltip", self.on_tree_tooltip)

        # ---- Barra de acciones en dos filas (ventana menos ancha) ----
        actions_frame = Gtk.Frame()
        box.append(actions_frame)

        actions_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        actions_vbox.set_margin_top(10)
        actions_vbox.set_margin_bottom(10)
        actions_vbox.set_margin_start(10)
        actions_vbox.set_margin_end(10)
        actions_frame.set_child(actions_vbox)

        # Fila 1: gestión de máquinas
        row_manage = Gtk.Box(spacing=6, homogeneous=True)
        actions_vbox.append(row_manage)

        self.btn_start = make_vbutton(
            "media-playback-start-symbolic", "Iniciar", "Arrancar las máquinas seleccionadas",
            lambda *_: self.on_action("vm_start"))
        self.btn_start.get_style_context().add_class("suggested-action")
        row_manage.append(self.btn_start)

        self.btn_shutdown = make_vbutton(
            "system-shutdown-symbolic", "Apagar", "Apagado limpio (ACPI) de las seleccionadas",
            lambda *_: self.on_action("vm_shutdown"))
        row_manage.append(self.btn_shutdown)

        self.btn_force = make_vbutton(
            "process-stop-symbolic", "Forzar apagado", "Apagado inmediato, solo si no responde",
            lambda *_: self.on_action("vm_force"))
        self.btn_force.get_style_context().add_class("destructive-action")
        row_manage.append(self.btn_force)

        actions_vbox.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Fila 2: captura y grabación
        row_capture = Gtk.Box(spacing=6, homogeneous=True)
        actions_vbox.append(row_capture)

        self.btn_view = make_vbutton(
            "video-display-symbolic", "Ver pantalla", "Ver la pantalla de la máquina en directo",
            lambda *_: self.on_action("preview"))
        row_capture.append(self.btn_view)

        self.btn_shot = make_vbutton(
            "camera-photo-symbolic", "Capturar", "Guardar una captura PNG de las seleccionadas",
            lambda *_: self.on_action("shot"))
        row_capture.append(self.btn_shot)

        self.btn_rec = make_vbutton(
            "media-record-symbolic", "Grabar", "Iniciar la grabación de vídeo (WebM)",
            lambda *_: self.on_action("rec_start"))
        row_capture.append(self.btn_rec)

        self.btn_stop = make_vbutton(
            "media-playback-stop-symbolic", "Detener", "Detener las grabaciones en curso",
            lambda *_: self.on_action("rec_stop"))
        row_capture.append(self.btn_stop)

        self.btn_copy = make_vbutton(
            "utilities-terminal-symbolic", "Comandos", "Mostrar los comandos virsh equivalentes",
            lambda *_: self.on_action("dry_run"))
        row_capture.append(self.btn_copy)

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

        # Refresco automático de la lista, conservando la selección
        self.refresh_source: int | None = GLib.timeout_add_seconds(
            AUTO_REFRESH_INTERVAL_S, self.on_auto_refresh
        )
        self.connect("close-request", self.on_close_request)

    # ------------------------------------------------------------------
    def on_auto_refresh(self) -> bool:
        """Temporizador: recarga la lista sin Selección ni avisos en el registro."""
        self.load_vms(announce=False)
        return True  # GLib.Source.CONTINUE: el temporizador sigue activo

    def on_close_request(self, *_args) -> bool:
        if getattr(self, "refresh_source", None) is not None:
            GLib.source_remove(self.refresh_source)
            self.refresh_source = None
        return False  # permite el cierre normal de la ventana

    # ------------------------------------------------------------------
    def on_tree_tooltip(self, _tree, x, y, keyboard, tooltip) -> bool:
        """Muestra un tooltip con el estado de la máquina bajo el cursor."""
        res = self.tree.get_path_at_pos(x, y)
        if not res:
            return False
        path, _col, _cx, _cy = res
        model = self.tree.get_model()
        try:
            itr = model.get_iter(path)
        except Exception:  # noqa: BLE001
            return False
        name = model.get_value(itr, 0)
        state = model.get_value(itr, 1)
        rec = model.get_value(itr, 2)
        texto = f"{name} — {state}"
        if rec:
            texto += "\n● Grabación de vídeo en curso"
        tooltip.set_text(texto)
        return True

    # ------------------------------------------------------------------
    def _visible(self, model, itr) -> bool:
        """Filtro del buscador: muestra las VMs cuyo nombre coincide."""
        text = self.search.get_text().strip().lower()
        if not text:
            return True
        return text in model.get_value(itr, 0).lower()

    def refilter(self) -> None:
        self.filter.refilter()

    # ------------------------------------------------------------------
    def log_msg(self, text: str) -> None:
        buf = self.log.get_buffer()
        end = buf.get_end_iter()
        buf.insert(end, text + "\n")
        # abre el registro automáticamente si hay un aviso o error
        if text.startswith("⚠") or text.startswith("✖"):
            self.expander.set_expanded(True)

    # ------------------------------------------------------------------
    def load_vms(self, announce: bool = True) -> None:
        """Recarga la lista de VMs conservando la selección actual.

        Con announce=False (refresco automático) no escribe en el registro.
        """
        selected = set(self.selected_vms())
        self.store.clear()
        vms = list_vms()
        if not vms:
            if announce:
                cmd = shlex.join([*virsh_prefix(), "list", "--all", "--name"])
                self.log_msg(
                    "No se encontraron VMs con: $ " + cmd + "\n"
                    "¿Está libvirtd en marcha? (systemctl status libvirtd)"
                )
            return
        for vm in vms:
            rec = "●" if vm["name"] in self.recordings else ""
            state = str(vm["state"])
            if vm.get("persistent") is False:
                state += " · transitorio"
            itr = self.store.append([str(vm["name"]), state, rec])
            if vm["name"] in selected:
                self.tree.get_selection().select_iter(itr)
        self.filter.refilter()
        if announce:
            uri = " ".join(virsh_prefix()[1:]) or "(URI por defecto)"
            self.log_msg(f"Cargadas {len(vms)} máquinas [{uri}]:")
            for vm in vms:
                self.log_msg(f"    • {vm['name']} — {vm['state']}")
            if not qemu_supports_record():
                ver = qemu_version() or "?"
                self.log_msg(
                    f"Aviso: QEMU {ver} no soporta grabación de vídeo (se necesita 7.1+). "
                    "Las capturas de pantalla sí funcionan."
                )

    # ------------------------------------------------------------------
    def set_rec_indicator(self, vm: str, recording: bool) -> None:
        """Actualiza el indicador ⏺ de una VM en la lista."""
        for row in self.store:
            if row[0] == vm:
                row[2] = "●" if recording else ""

    # ------------------------------------------------------------------
    def selected_vms(self) -> list[str]:
        model, paths = self.tree.get_selection().get_selected_rows()
        return [model[p][0] for p in paths]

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
    def close_preview(self, win: Gtk.Window) -> bool:
        """Limpia la referencia de una ventana de vista previa al cerrarla."""
        if win in self.previews:
            self.previews.remove(win)
        return False  # permite el cierre normal

    # ------------------------------------------------------------------
    def on_action(self, action: str) -> None:
        vms = self.selected_vms()
        if not vms:
            self.log_msg("⚠ Selecciona al menos una máquina en la lista.")
            return
        fps = self.spin_fps.get_value_as_int() if hasattr(self, "spin_fps") else 30

        for vm in vms:
            if action == "shot":
                ok, msg, cmds = screenshot(vm, self.out_dir)
                self.log_msg(("✔ " if ok else "✖ ") + msg)
                for c in cmds:
                    self.log_msg("    $ " + c)
            elif action == "rec_start":
                ok, msg, path = record_start(vm, self.out_dir, fps)
                self.log_msg(("✔ " if ok else "✖ ") + msg)
                if ok:
                    self.recordings[vm] = path
                    self.set_rec_indicator(vm, True)
            elif action == "rec_stop":
                ok, msg = record_stop(vm)
                self.log_msg(("✔ " if ok else "✖ ") + msg)
                self.recordings.pop(vm, None)
                self.set_rec_indicator(vm, False)
            elif action == "preview":
                uri = vm_display_uri(vm)
                if not uri:
                    self.log_msg(
                        f"⚠ [{vm}] Sin URI de pantalla. ¿Está en ejecución y con "
                        "gráficos SPICE/VNC?"
                    )
                    continue
                self.log_msg(f"✔ [{vm}] Abriendo visor: {uri}")
                win = VMPreviewWindow(self.get_application(), vm, uri, self)
                win.connect("close-request", lambda w: self.close_preview(w))
                self.previews.append(win)
                win.present()
            elif action == "vm_start":
                ok, msg, cmd = vm_start(vm)
                self.log_msg(("✔ " if ok else "✖ ") + msg + "    $ " + cmd)
            elif action in ("vm_shutdown", "vm_force"):
                if vm in self.recordings:
                    self.log_msg(
                        f"⚠ [{vm}] Hay una grabación en curso. Deten la grabación "
                        "antes de apagar la máquina."
                    )
                    continue
                ok, msg, cmd = vm_shutdown(vm, force=(action == "vm_force"))
                self.log_msg(("✔ " if ok else "✖ ") + msg + "    $ " + cmd)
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


if __name__ == "__main__":
    app = CapturadorApp()
    app.run([])
