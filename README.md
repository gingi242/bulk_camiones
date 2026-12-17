# Escaneo de camiones con dos LMS511

El script registra los perfiles 2D de ambos sensores durante una pasada manual por el pórtico. Requiere Python 3.11 o superior y acceso desde el PC a las dos direcciones IP.

| Sensor | Dirección IP | Montaje |
| --- | --- | --- |
| Vertical | `198.168.1.13` | Escaneo de arriba hacia abajo |
| Horizontal | `198.168.1.12` | Escaneo en el plano horizontal |

La adquisición usa `LMDscandata` en CoLa A por TCP `2111`. Los sensores deben estar en modo de medición. [Manual de SICK LMS5xx](https://www.sick.com/media/docs/4/14/514/operating_instructions_lms5xx_2d_lidar_sensors_en_im0037514.pdf#page=154)

## Orquestador gráfico

Abre el panel con Python 3.11 o superior y Tkinter, incluido en la instalación estándar de Python para Windows.

```powershell
python .\orquestador_gui.py
```

1. Selecciona **Sensores LMS511**, revisa las IP y la carpeta de capturas, y pulsa **Iniciar captura**. El estado **Grabando** aparece cuando llegan escaneos de ambos sensores.
2. Usa **Pausar guardado** para dejar de escribir el archivo mientras sigues viendo ambos perfiles. **Reanudar guardado** continúa en la misma sesión. Los tiempos de los escaneos permiten identificar el intervalo de pausa.
3. Pulsa **Detener** al terminar la pasada. El panel cierra las conexiones y el archivo. **Abrir carpeta** abre la carpeta de la sesión más reciente.

El panel muestra la frecuencia de recepción, los escaneos recibidos y guardados, y el tiempo desde la última lectura de cada sensor. Puedes cambiar el eco y el alcance de la vista durante la captura. Los ejes de ambos perfiles están en metros y usan las coordenadas locales del sensor. En la vista vertical, el eje Y positivo se dibuja hacia abajo. Los ajustes de vista solo afectan el gráfico.

Selecciona **Simulación** para practicar con perfiles generados por el programa. Las sesiones simuladas quedan en la subcarpeta `demo` del destino y llevan `simulated: true` en cada registro.

## Capturar una pasada por consola

```powershell
python .\escanear_camiones.py
```

Espera el mensaje `Ambos sensores en captura` antes de que el camión entre bajo el pórtico. Presiona `Ctrl+C` una vez que haya salido. Para un cierre automático, usa `--duracion 30`. El conteo empieza cuando ambos sensores ya enviaron su primer escaneo. También se guardan las lecturas que llegan del primer sensor mientras se espera al segundo.

`--ip-vertical`, `--ip-horizontal` y `--puerto` permiten cambiar los destinos. `--espera` configura el máximo de segundos por conexión o por escaneo. `--salida` cambia la carpeta de destino. Consulta `--help` para ver los valores predeterminados.

## Guardar en PostgreSQL

Aplica [bbdd/esquema.sql](bbdd/esquema.sql) a la base local y asegúrate de que el cliente `psql` esté en el PATH. Usa el rol con el que instalaste el esquema o uno con permisos sobre `esc_camiones` y para crear tablas temporales. La conexión usa `127.0.0.1` y la base `bulk_camiones` por defecto. Puedes cambiar el destino con `PGHOST`, `PGPORT`, `PGDATABASE` y `PGUSER`. Si el servidor pide contraseña, configúrala en `%APPDATA%\postgresql\pgpass.conf` o indica un archivo con `PGPASSFILE`.

Ejecuta la consola o el panel con `--postgres` para cargar automáticamente cada sesión al cerrarla.

```powershell
$env:PGUSER = "postgres"
python .\escanear_camiones.py --postgres
python .\orquestador_gui.py --postgres
```

La carga guarda en una transacción los perfiles registrados y sus ecos, tanto en sesiones completas como incompletas. El programa muestra el identificador de la sesión en PostgreSQL y conserva el JSONL local. Si la carga falla, puedes corregir la conexión e importar ese archivo cerrado desde su carpeta de sesión. Repetir la carga del mismo archivo devuelve el mismo identificador.

```powershell
python .\escanear_camiones.py --importar-jsonl ".\capturas\<sesión>\escaneos.jsonl"
```

## Leer una captura

Cada sesión crea `capturas/<sesión>/escaneos.jsonl`, con una línea JSON por escaneo de cualquiera de los dos sensores. Si se pierde una conexión o falta un sensor, la sesión termina con error y conserva los datos en `escaneos.incompletos.jsonl`.

- `sensor` e `ip` identifican el origen. `serial_number`, `scan_counter` y `telegram_counter` provienen del LMS511.
- `received_unix_ns` registra el instante de recepción en el PC en nanosegundos desde la época Unix. `elapsed_ns` mide el tiempo desde el inicio de la sesión con el mismo reloj monotónico para ambos sensores.
- `sensor_scan_start_us` y `sensor_transmission_us` corresponden al reloj interno de cada LMS511 y se expresan en microsegundos desde que se encendió.
- `distance_channels` contiene los ecos de distancia habilitados. Cada canal trae `distances_mm`, `start_angle_deg` y `angle_step_deg`. El ángulo de la muestra `i` es `start_angle_deg + i * angle_step_deg`, con `i` desde cero. Un `null` conserva la posición de una muestra sin distancia válida.

Cada perfil queda expresado en el plano local de su sensor. Para reconstruir la geometría del camión en 3D habrá que medir la pose de cada sensor respecto del pórtico y asociar los perfiles al avance del camión.
