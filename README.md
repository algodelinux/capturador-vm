# Capturador VM

Aplicación de escritorio GTK 4 para **gestionar, visualizar, capturar y grabar** máquinas virtuales de libvirt (las de GNOME Boxes, virt-manager o virsh), con soporte de selección múltiple y creación de máquinas desde una ISO.

## Características

- **Gestión de máquinas**: iniciar, apagado limpio (ACPI) y forzado, con protección que impide apagar una máquina mientras se está grabando.
- **Creación de máquinas** desde una imagen ISO configurando nombre, RAM, disco y vCPUs (usa `virt-install` bajo el capó).
- **Visor en directo** SPICE/VNC integrado, con teclado y ratón conectados a la VM y captura instantánea con **Ctrl+S**.
- **Capturas de pantalla** (`screendump` del framebuffer completo, convertido a PNG con ImageMagick).
- **Grabación de vídeo WebM** (QEMU ≥ 7.1), con indicador por máquina y FPS configurables.
- **Selección múltiple**: toda acción se aplica a las máquinas seleccionadas de una sola vez.
- **Buscador** de máquinas por nombre, registro de operaciones plegable y **tooltips** en toda la interfaz.
- **Comandos equivalentes**: muestra los comandos `virsh` que ejecuta, útil para formación y documentación.

## Requisitos

Debian 12 o posterior, Ubuntu 22.04 LTS o posterior (u otra distribución con GTK 4 y libvirt). Instalación desde el paquete `.deb`:

```bash
sudo apt install ./capturador-vm_1.3_all.deb
```

Tu usuario necesita acceso a libvirt:

```bash
sudo usermod -aG libvirt,kvm $USER
# cierra sesión y vuelve a entrar
```

Lanza la aplicación desde el menú de tu escritorio o con `capturador-vm`.

## Compilar el paquete desde el fuente

```bash
sudo apt install build-essential devscripts debhelper lintian
dpkg-buildpackage -us -uc
lintian ../capturador-vm_1.3_all.changes
sudo apt install ../capturador-vm_1.3_all.deb
```

## Estructura del proyecto

```
capturador-vm/
├── capturador_vm.py        # Aplicación (GTK 4, un solo fichero)
├── debian/                 # Empaquetado Debian
└── README.md
```

## Uso rápido

1. Selecciona una o varias máquinas en la lista (Ctrl+clic para varias).
2. Usa la barra de acciones inferior: **Iniciar**, **Apagar**, **Forzar apagado**, **Ver pantalla**, **Capturar**, **Grabar**, **Detener** o **Comandos**.
3. En **Ver pantalla**, captura el fotograma exacto con **Ctrl+S**.
4. La configuración (carpeta de salida y FPS) está en el botón de ajustes de la barra de título; el botón **+** crea máquinas nuevas.

## Hoja de ruta

- [ ] Refresco automático de la lista tras iniciar/apagar máquinas
- [ ] Distinguir dominios transitorios al crear máquinas nuevas
- [ ] Mezcla de audio con ffmpeg al terminar la grabación
- [ ] Conexiones remotas (`qemu+ssh://`)

## Licencia

Copyright © 2026 Esteban Manuel Navas Martin. Software libre bajo [GPL-3.0 o posterior](LICENSE).
