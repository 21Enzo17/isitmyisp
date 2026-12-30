---
title: Panel central
description: Todas las empresas que cuidás en una sola pantalla, con un aviso cuando una deja de reportar.
---
# Panel central

Si cuidás la red de varias empresas, el panel central las junta en una pantalla: **cuál tiene un problema, de quién es la culpa y cuál dejó de reportar**. Es el mismo programa en otro modo: no mide nada, recibe lo que le mandan los monitores.

Cada monitor sigue midiendo y guardando sus datos aunque el panel esté apagado.

Podés [verlo con empresas inventadas](/es/hub/), o en tu equipo con `isitmyisp --lang es demo --hub`.

## Levantar el panel

En un servidor al que lleguen todas las empresas:

```bash
docker run -d --name isitmyisp-hub --restart unless-stopped \
  -p 127.0.0.1:8080:8080 -v isitmyisp-hub:/data \
  -e TZ=America/Argentina/Jujuy -e ISITMYISP_SECURE_COOKIES=1 \
  21enzo03/isitmyisp --lang es hub --bind 0.0.0.0:8080
```

Los logs (`docker logs isitmyisp-hub`) muestran el link para crear la cuenta de administrador.

- **HTTPS es obligatorio por internet.** Poné adelante un proxy inverso (Caddy, nginx, un túnel de Cloudflare) que pase el encabezado `Host` original. Con `http://`, los monitores solo aceptan direcciones de tu red o de una VPN como Tailscale.
- **Completá la dirección del panel** en **Configuración → Alertas**. Con esa dirección se arman los códigos de conexión.
- **`TZ` importa:** los horarios de atención de cada empresa se leen en la hora del panel.

## Conectar una empresa

1. En el panel, tocá **Agregar empresa** y ponele nombre. Te da un **código de conexión**, que se muestra una sola vez.
2. En el monitor de esa empresa, abrí **Configuración → Acceso → Panel central**, pegá el código y tocá **Conectar**.

La conexión sale siempre desde el monitor: en la empresa no hay que abrir ningún puerto. Si el código se pierde o se filtra, generá otro desde la página de la empresa: el anterior deja de funcionar en el momento.

## Usar el panel

- **Arriba está el resumen**, separado en tres: cuántas no reportan, cuántas tienen fallas de internet y cuántas hay para revisar (un túnel, un equipo, un servicio). Tocá un grupo para ver solo esas empresas. Con nueve empresas o más aparece un buscador por nombre, sede o proveedor.
- **Tocá una fila** para ver qué se sabe del problema, la evidencia y qué se descartó. El panel te da la información; qué hacer lo decidís vos.
- **Contacto y notas:** guardá a quién llamar, el teléfono y lo que necesites tener a mano (número de cliente, dónde está el equipo). El nombre y el teléfono también van en las alertas de esa empresa.
- **Lo estoy viendo:** avisa a los demás que alguien se ocupa y baja la empresa en la lista. Si aparece otro problema, vuelve a figurar como nuevo.
- **Ver panel completo:** abre el panel de esa empresa tal como se ve allá: el gráfico con zoom, los destinos, los servicios, los dispositivos, los túneles, las llamadas, los incidentes y el informe para el ISP. Es solo para mirar: la configuración se cambia en el monitor de la empresa. Si no reporta, ves lo que midió hasta ese momento, y cuando vuelve se completa solo.
- **Si una empresa no reporta**, sus cifras aparecen como "sin datos": las últimas que mandó ya no dicen cómo está.
- **Si no configuraste ninguna alerta**, el panel lo dice arriba de todo.

## Qué avisa

Los avisos se configuran igual que en un monitor ([Alertas](alerts.md)) y empiezan con el nombre de la empresa.

- **Los incidentes de cada empresa**, con la causa, lo que se sabe, la evidencia y el contacto que cargaste.
- **Que una dejó de reportar**, a los 3 minutos. Desde afuera no se puede saber si es internet, la luz o el monitor desenchufado, y el aviso lo dice así. Cuando vuelve, el monitor cuenta qué midió mientras tanto: la causa del corte, o que el equipo se reinició, señal de un corte de luz.
- **Que ninguna reporta.** Si tres o más dejan de reportar a la vez, lo más probable es que falle la conexión del panel: llega un solo aviso, no uno por empresa.

**Locales que apagan todo de noche:** cargá el horario de atención en el monitor y activá *Retener las alertas con el local cerrado*. El panel lo respeta: no avisa mientras está cerrado, y al abrir le da unos minutos para arrancar.

## Qué se manda

Cada minuto, y en el momento en que cambia un incidente: el veredicto, los incidentes de los últimos 7 días con hasta tres líneas de evidencia (pueden incluir IP de tu red y del camino) y, si la falla es del proveedor, qué se descartó y cuánto se usaba el enlace, el nombre del proveedor, la disponibilidad y la latencia, la versión y hace cuánto está prendido el equipo. Si activaste el silencio fuera de horario, también el horario de atención. No manda contraseñas.

También manda **sus mediciones**, comprimidas, para que puedas ver su panel completo: lo que respondió cada destino, los incidentes con toda su evidencia, los cambios de camino, los tests de velocidad y los nombres y las direcciones de sus servicios, dispositivos y túneles. No van contraseñas, ni la comunidad SNMP, ni los canales de alerta, ni lo que lleve una URL después del `?`. El panel guarda 7 días de mediciones (unos 6 MB por día y por empresa) y 31 de incidentes y disponibilidad, un archivo por empresa en la carpeta `sites`, al lado de su base de datos.

**Para mandar solo el resumen**, destildá la opción en el monitor, en **Configuración → Acceso → Panel central**: el panel borra las mediciones que tenía de esa empresa. Si el reloj del monitor está mal, las mediciones no se mandan hasta que se corrija.

El contacto y las notas se guardan solo en el panel.

## Límites de esta versión

- Todos los usuarios del panel ven todas las empresas. No le des acceso a un cliente.
- El informe mensual se sigue generando en cada monitor, y el informe del panel completo llega hasta 7 días atrás.
